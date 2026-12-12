"""Account connections against the platforms' current official sign-in methods.

Fake transports only: nothing here reaches Meta, TikTok or X, publishes
content or spends API credits.

* Instagram API with Unified Login (Meta's recommended setup for new apps):
  Facebook Login for Business with a configuration ID, an HTTPS redirect,
  ``graph.facebook.com`` and resumable Reels upload on ``rupload.facebook.com``
  (developers.facebook.com/documentation/instagram-platform/
  instagram-api-with-unified-login/get-started, content-publishing).
* Instagram API with Instagram Login (legacy setups) keeps working unchanged.
* TikTok Login Kit for Desktop: PKCE challenge is the hex SHA-256 of the
  verifier; drafts go to the creator's inbox.
* X: OAuth 2.0 with PKCE on the 127.0.0.1 callback.
"""
import hashlib
import json
import os
import urllib.parse
from pathlib import Path

import pytest

from publishing import status as S
from publishing.base import NeedsConfiguration, PublishError
from test_publishing import (DESTS, IG_ID, FakeSocial, call, clip_in, configure_all,  # noqa: F401
                             connect, run_until_settled, studio, world)

FB_TOKEN = "FB-bisu-token-0123456789"
META_SECRET = "meta-app-secret-xyz789"
CONFIG_ID = "1122334455667788"
REDIRECT = "https://chopify.example.net/meta/callback"
SECOND_IG = "17841400000000002"


class FakeMeta(FakeSocial):
    """FakeSocial plus Meta's graph.facebook.com and rupload.facebook.com."""

    def __init__(self):
        super().__init__()
        self.ig_accounts = [{"id": IG_ID, "username": "gta_clips"}]
        self.rupload = []
        self.rupload_fail = 0

    def __call__(self, method, url, headers=None, body=None, timeout=None):
        parts = urllib.parse.urlsplit(url)
        host, path = parts.netloc, parts.path
        if host not in ("graph.facebook.com", "rupload.facebook.com"):
            return super().__call__(method, url, headers, body, timeout)
        query = dict(urllib.parse.parse_qsl(parts.query))
        if hasattr(body, "read"):
            body = body.read()
        self.calls.append({"method": method, "host": host, "path": path, "query": query,
                           "headers": dict(headers or {}), "body": body or b""})
        for fragment, (status, data) in list(self.fail_next.items()):
            if fragment in path:
                del self.fail_next[fragment]
                return self.answer(status, data)
        form =dict(urllib.parse.parse_qsl((body or b"").decode(errors="ignore"))) \
            if host == "graph.facebook.com" and isinstance(body, (bytes, bytearray)) else {}
        if host == "rupload.facebook.com":
            assert method == "POST" and path == "/ig-api-upload/v27.0/C-1"
            assert headers["Authorization"] == f"OAuth {FB_TOKEN}"
            assert headers["offset"] == "0" and int(headers["file_size"]) == len(body)
            if self.rupload_fail:
                self.rupload_fail -= 1
                return self.answer(503, {"debug_info": {"retriable": True}})
            self.rupload.append(len(body))
            return self.answer(200, {"success": True, "message": "Upload successful."})
        if path == "/v27.0/oauth/access_token":
            assert method == "GET" and query["client_secret"] == META_SECRET
            assert query["client_id"] == "998877665544" and query["code"] == "meta-code-1"
            return self.answer(200, {"access_token": FB_TOKEN, "token_type": "bearer"})
        assert query.get("access_token") == FB_TOKEN, "every Graph call carries the token"
        if path == "/v27.0/me":
            assert query["fields"] == "client_business_id"
            return self.answer(200, {"client_business_id": "BIZ-1", "id": "SU-1"})
        if path == "/v27.0/me/assigned_instagram_accounts":
            assert query["fields"] == "id,username"
            return self.answer(200, {"data": self.ig_accounts, "paging": {}})
        if path.endswith("/media") and method == "POST":
            assert form["media_type"] == "REELS" and form["upload_type"] == "resumable"
            assert "video_url" not in form, "no public hosting with Unified Login"
            self.ig_media_owner = path.split("/")[2]
            return self.answer(200, {"id": "C-1", "uri":
                                     "https://rupload.facebook.com/ig-api-upload/v27.0/C-1"})
        if path.endswith("/C-1"):
            state = self.ig_status.pop(0) if len(self.ig_status) > 1 else self.ig_status[0]
            return self.answer(200, {"status_code": state, "id": "C-1"})
        if path.endswith("/content_publishing_limit"):
            used, total = self.ig_quota
            return self.answer(200, {"data": [{"quota_usage": used,
                                               "config": {"quota_total": total}}]})
        if path.endswith("/media_publish"):
            assert form["creation_id"] == "C-1"
            self.ig_status = ["PUBLISHED"]
            return self.answer(200, {"id": "M-1"})
        if path.endswith("/M-1"):
            return self.answer(200, {"permalink": "https://www.instagram.com/reel/AbC/"})
        raise AssertionError(f"unexpected Meta request {method} {url}")


@pytest.fixture
def social():
    return FakeMeta()


def unified(pub, **extra):
    pub.configure("instagram", {"login_method": "unified", "app_id": "998877665544",
                                "app_secret": META_SECRET, "config_id": CONFIG_ID,
                                "redirect_url": REDIRECT, **extra})


def sign_in_unified(pub):
    url = pub.connect("instagram")
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    landed = f"{REDIRECT}?code=meta-code-1&state={query['state']}#_=_"
    return url, query, pub.finish_redirect("instagram", landed)


# ---------------------------------------------------------------- Instagram: Unified Login

def test_unified_login_uses_the_facebook_login_for_business_dialog(world):
    unified(world.pub)
    url = world.pub.connect("instagram")
    parts = urllib.parse.urlsplit(url)
    query = dict(urllib.parse.parse_qsl(parts.query))
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "www.facebook.com",
                                                         "/dialog/oauth")
    assert query["client_id"] == "998877665544" and query["config_id"] == CONFIG_ID
    assert query["redirect_uri"] == REDIRECT and query["response_type"] == "code"
    assert len(query["state"]) >= 24
    assert "scope" not in query, "permissions come from the configuration"
    assert META_SECRET not in url
    conn = world.pub.connections()["instagram"]
    assert conn["redirect_uri"] == REDIRECT, "Settings shows the HTTPS URL to register"
    assert conn["login_method"] == "unified" and conn["state"] == S.NOT_CONNECTED


def test_unified_login_exchanges_the_code_and_finds_the_shared_account(world, social):
    unified(world.pub)
    _, _, result = sign_in_unified(world.pub)
    assert result["username"] == "gta_clips"
    token = world.pub.vault.read("instagram", "token")
    assert token["login"] == "unified" and token["access_token"] == FB_TOKEN
    assert token["user_id"] == IG_ID and token["client_business_id"] == "BIZ-1"
    assert token["expires_at"] is None, "expiry comes from the configuration; none was given"
    exchange = [c for c in social.calls if c["path"] == "/v27.0/oauth/access_token"]
    assert len(exchange) == 1 and exchange[0]["host"] == "graph.facebook.com"
    conn = world.pub.connections()["instagram"]
    assert conn["state"] == S.CONNECTED and conn["can_publish"] is True, \
        "no media hosting needed: Reels upload straight to Meta"
    assert conn["account"] == {"id": IG_ID, "name": "gta_clips", "type": None}
    assert "Media hosting" not in " ".join(conn["requires"])


def test_unified_login_checks_state_errors_and_the_redirect(world, social):
    unified(world.pub)
    world.pub.connect("instagram")
    with pytest.raises(ValueError, match="state"):
        world.pub.finish_redirect("instagram", f"{REDIRECT}?code=c&state=forged")
    url = world.pub.connect("instagram")
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["state"]
    with pytest.raises(PublishError, match="cancelled or refused"):
        world.pub.finish_redirect("instagram", f"{REDIRECT}?error=access_denied&state={state}")
    with pytest.raises(ValueError, match="address"):
        world.pub.finish_redirect("instagram", "not a url")
    assert not world.pub.vault.read("instagram", "token")
    assert social.count("graph.facebook.com/v27.0/oauth") == 0


def test_unified_login_configuration_is_validated(world):
    with pytest.raises(ValueError, match="HTTPS"):
        world.pub.configure("instagram", {"login_method": "unified",
                                          "redirect_url": "http://127.0.0.1:8765/cb"})
    with pytest.raises(ValueError, match="configuration ID"):
        world.pub.configure("instagram", {"config_id": "abc-123"})
    with pytest.raises(ValueError, match="login method"):
        world.pub.configure("instagram", {"login_method": "password"})
    world.pub.configure("instagram", {"login_method": "unified", "app_id": "998877665544"})
    conn = world.pub.connections()["instagram"]
    assert conn["state"] == S.NEEDS_CONFIGURATION
    assert "configuration ID" in conn["reason"] and "HTTPS redirect" in conn["reason"]
    with pytest.raises(NeedsConfiguration):
        world.pub.connect("instagram")


def test_unified_login_without_a_shared_instagram_account_saves_nothing(world, social):
    unified(world.pub)
    social.ig_accounts = []
    with pytest.raises(PublishError, match="No Instagram professional account"):
        sign_in_unified(world.pub)
    assert not world.pub.vault.read("instagram", "token")


def test_unified_login_with_several_accounts_lets_you_choose(world, social):
    unified(world.pub)
    social.ig_accounts = [{"id": IG_ID, "username": "gta_clips"},
                          {"id": SECOND_IG, "username": "gta_highlights"}]
    sign_in_unified(world.pub)
    conn = world.pub.connections()["instagram"]
    assert conn["account"]["id"] == IG_ID
    assert [a["name"] for a in conn["accounts"]] == ["gta_clips", "gta_highlights"]
    world.pub.select_account("instagram", SECOND_IG)
    assert world.pub.connections()["instagram"]["account"]["name"] == "gta_highlights"
    with pytest.raises(ValueError, match="not shared"):
        world.pub.select_account("instagram", "999")


def test_unified_login_accepts_a_dashboard_token(world, social):
    unified(world.pub)
    result = world.pub.use_token("instagram", FB_TOKEN)
    assert result["username"] == "gta_clips"
    token = world.pub.vault.read("instagram", "token")
    assert token["login"] == "unified" and token["user_id"] == IG_ID
    assert social.count("graph.instagram.com") == 0


def test_unified_reel_uploads_resumably_without_media_hosting(world, social):
    unified(world.pub)
    sign_in_unified(world.pub)
    job = world.pub.publish(world.pid, world.clip.name, [DESTS["instagram"]],
                            confirm=True)["results"]["instagram"]["job"]
    job = run_until_settled(world.pub, job["id"])
    assert job["state"] == S.PUBLISHED and job["result"]["post_id"] == "M-1"
    assert job["result"]["url"] == "https://www.instagram.com/reel/AbC/"
    assert social.rupload == [200_000], "the clip went to rupload.facebook.com once"
    assert social.ig_media_owner == IG_ID
    assert social.count("storage.example.com") == 0 and social.count("graph.instagram.com") == 0
    assert FB_TOKEN not in json.dumps(world.pub.public_job(job))


def test_unified_upload_interruption_retries_into_the_same_container(world, social):
    unified(world.pub)
    sign_in_unified(world.pub)
    social.rupload_fail = 1
    job = world.pub.publish(world.pid, world.clip.name, [DESTS["instagram"]],
                            confirm=True)["results"]["instagram"]["job"]
    job = run_until_settled(world.pub, job["id"])
    assert job["state"] == S.PUBLISHED
    assert sum(c["path"].endswith("/media") for c in social.calls) == 1, "one container only"
    assert social.rupload == [200_000] and social.count("/media_publish") == 1


def test_unified_publish_is_not_repeated_for_the_same_clip(world, social):
    unified(world.pub)
    sign_in_unified(world.pub)
    first = world.pub.publish(world.pid, world.clip.name, [DESTS["instagram"]], confirm=True)
    run_until_settled(world.pub, first["results"]["instagram"]["job"]["id"])
    again = world.pub.publish(world.pid, world.clip.name, [DESTS["instagram"]], confirm=True)
    assert again["results"]["instagram"]["duplicate"] is True
    assert social.count("/media_publish") == 1


# ---------------------------------------------------------------- Instagram: legacy stays

def test_legacy_instagram_login_connection_survives_switching_to_unified(world, social):
    configure_all(world.pub)                        # legacy app + media hosting
    connect(world.pub, "instagram")
    unified(world.pub)                              # the app settings now say Unified Login
    conn = world.pub.connections()["instagram"]
    assert conn["state"] == S.CONNECTED and conn["account"]["name"] == "gta_clips"
    assert conn["account_login"] == "instagram"
    job = world.pub.publish(world.pid, world.clip.name, [DESTS["instagram"]],
                            confirm=True)["results"]["instagram"]["job"]
    job = run_until_settled(world.pub, job["id"])
    assert job["state"] == S.PUBLISHED
    assert [c["host"] for c in social.calls if c["path"].endswith(f"/{IG_ID}/media")] == \
        ["graph.instagram.com"]
    assert social.count("graph.facebook.com") == 0 and social.hosted == {}, \
        "the legacy path still uses media hosting and cleans up"


def test_legacy_instagram_login_is_still_the_default(world):
    world.pub.configure("instagram", {"app_id": "1234567890", "app_secret": "s3cret-value"})
    conn = world.pub.connections()["instagram"]
    assert conn["login_method"] == "instagram"
    assert conn["redirect_uri"] == "http://127.0.0.1:8765/oauth/instagram/callback"
    assert any("Media hosting" in r for r in conn["requires"])


# ---------------------------------------------------------------- TikTok

def test_tiktok_desktop_pkce_challenge_is_hex_sha256(world, social):
    configure_all(world.pub)
    query = connect(world.pub, "tiktok")
    verifier = social.verifiers["tiktok"]
    assert query["code_challenge"] == hashlib.sha256(verifier.encode()).hexdigest()
    assert query["code_challenge_method"] == "S256"
    assert 43 <= len(verifier) <= 128
    assert query["redirect_uri"] == "http://127.0.0.1:8765/oauth/tiktok/callback"


def test_tiktok_draft_states_are_distinct_until_tiktok_confirms_the_post(world, social):
    configure_all(world.pub)
    connect(world.pub, "tiktok")
    job = world.pub.publish(world.pid, world.clip.name, [DESTS["tiktok"]],
                            confirm=True)["results"]["tiktok"]["job"]
    world.pub.queue.step(job["id"])                 # init + upload
    job = world.pub.queue.get(job["id"])
    assert job["state"] == S.DRAFT_UPLOADED and job["label"] == "Draft uploaded to TikTok"
    world.clock.advance(60)
    world.pub.queue.process()                       # PROCESSING_UPLOAD
    assert world.pub.queue.get(job["id"])["state"] == S.DRAFT_UPLOADED
    world.clock.advance(60)
    world.pub.queue.process()                       # SEND_TO_USER_INBOX
    job = world.pub.queue.get(job["id"])
    assert job["state"] == S.AWAITING_USER
    assert job["label"] == "Awaiting the creator to complete publishing inside TikTok"
    assert job["result"] == {}
    world.clock.advance(3600)
    world.pub.queue.process()                       # PUBLISH_COMPLETE
    job = world.pub.queue.get(job["id"])
    assert job["state"] == S.PUBLISHED and job["label"] == "Published"


def test_tiktok_missing_credentials_and_wrong_state_are_refused(world, social):
    with pytest.raises(NeedsConfiguration):
        world.pub.connect("tiktok")
    configure_all(world.pub)
    world.pub.connect("tiktok")
    with pytest.raises(ValueError, match="state"):
        world.pub.finish("tiktok", "forged", code="c")
    assert social.count("open.tiktokapis.com/v2/oauth/token") == 0


# ---------------------------------------------------------------- X

def test_x_uses_pkce_s256_on_the_loopback_callback(world, social):
    import base64
    configure_all(world.pub)
    query = connect(world.pub, "x")
    verifier = social.verifiers["x"]
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()) \
        .rstrip(b"=").decode()
    assert query["code_challenge"] == expected and query["code_challenge_method"] == "S256"
    assert query["redirect_uri"] == "http://127.0.0.1:8765/oauth/x/callback"
    assert set(query["scope"].split()) == {"tweet.read", "tweet.write", "users.read",
                                           "media.write", "offline.access"}


def test_x_missing_client_id_is_refused_before_any_request(world, social):
    with pytest.raises(NeedsConfiguration):
        world.pub.connect("x")
    assert social.calls == []


# ---------------------------------------------------------------- Studio and secrets

def test_studio_finishes_unified_login_from_the_pasted_address(studio, social):
    status, _ = call(studio, "/api/publishing/instagram/configure", {"values": {
        "login_method": "unified", "app_id": "998877665544", "app_secret": META_SECRET,
        "config_id": CONFIG_ID, "redirect_url": REDIRECT}})
    assert status == 200
    status, data = call(studio, "/api/publishing/instagram/connect", {})
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(data["url"]).query))["state"]
    status, data = call(studio, "/api/publishing/instagram/code",
                        {"url": f"{REDIRECT}?code=meta-code-forged&state=forged"})
    assert status == 400 and "state" in data["error"]
    status, data = call(studio, "/api/publishing/instagram/code",
                        {"url": f"{REDIRECT}?code=meta-code-1&state={state}"})
    assert status == 200 and data["username"] == "gta_clips"
    status, overview = call(studio, "/api/publishing")
    text = json.dumps(overview)
    assert overview["connections"]["instagram"]["state"] == S.CONNECTED
    assert FB_TOKEN not in text and META_SECRET not in text
    status, _ = call(studio, "/api/publishing/instagram/account", {"id": IG_ID})
    assert status == 200


def test_no_secret_reaches_logs_responses_or_error_messages(world, social):
    unified(world.pub)
    sign_in_unified(world.pub)
    social.fail_next["/v27.0/oauth/access_token"] = (400, {"error": {
        "message": f"Invalid client_secret {META_SECRET} for token {FB_TOKEN}", "code": 1}})
    url = world.pub.connect("instagram")
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["state"]
    with pytest.raises(PublishError) as caught:
        world.pub.finish_redirect("instagram", f"{REDIRECT}?code=meta-code-1&state={state}")
    assert META_SECRET not in str(caught.value) and FB_TOKEN not in str(caught.value)
    text = json.dumps(world.pub.overview())
    assert META_SECRET not in text and FB_TOKEN not in text
    logs = Path(os.environ["CHOPIFY_LOG_DIR"])
    written = "".join(p.read_text(errors="ignore") for p in logs.rglob("*") if p.is_file())
    assert META_SECRET not in written and FB_TOKEN not in written


def test_tiktok_and_x_sign_in_errors_never_echo_secrets(world, social):
    from publishing.base import TokenExpired
    configure_all(world.pub)
    for platform, path, secret in (("tiktok", "/v2/oauth/token/", "tt-secret-abcdef"),
                                   ("x", "/2/oauth2/token", "x-client-secret-123")):
        url = world.pub.connect(platform)
        state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["state"]
        social.fail_next[path] = (400, {"error": "invalid_client",
                                        "error_description": f"bad secret {secret} / code-xyz1"})
        with pytest.raises(TokenExpired) as caught:
            world.pub.finish(platform, state, code="code-xyz1")
        assert secret not in str(caught.value) and "code-xyz1" not in str(caught.value)
