"""Publishing to YouTube, Instagram, TikTok and X through the official APIs,
tested against a fake transport (no network, no posts, no API credits; the
real transport is blocked in conftest.py)."""
import base64
import hashlib
import json
import threading
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

import dashboard
import projects
from publishing import status as S
from publishing import transport
from publishing.credentials import Vault
from publishing.media_host import presign
from publishing.service import Publisher
from test_youtube import CLIENT, FakeGoogle, queue_for, sign_in
from test_youtube import Clock as _Clock
from youtube_auth import YouTubeAccount


class Clock(_Clock):
    def advance(self, seconds):
        self.now += seconds

URL = "https://youtu.be/CukYTtF72KY"
IG_ID = "17841400000000001"


# ---------------------------------------------------------------- fake world

class FakeSocial:
    """Instagram Graph API, TikTok Open API, X API v2 and an S3 bucket."""

    def __init__(self):
        self.calls = []
        self.ig_status = ["IN_PROGRESS", "FINISHED"]
        self.ig_quota = (1, 50)
        self.ig_account_type = "BUSINESS"
        self.tt_status = ["PROCESSING_UPLOAD", "SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"]
        self.tt_scope = "user.info.basic,video.upload"
        self.tt_error = None
        self.x_processing = ["in_progress", "succeeded"]
        self.x_post = (201, {"data": {"id": "1900000000000000001", "text": "x"}})
        self.lose_next = set()          # paths whose next request "loses" its answer
        self.fail_next = {}             # path fragment -> (status, body)
        self.hosted = {}
        self.refreshes = {"ig": 0, "tt": 0, "x": 0}
        self.verifiers = {}

    def answer(self, status, data=None, headers=None):
        return status, headers or {}, json.dumps(data or {}).encode()

    def __call__(self, method, url, headers=None, body=None, timeout=None):
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        if hasattr(body, "read"):
            body = body.read()
        self.calls.append({"method": method, "host": parts.netloc, "path": parts.path,
                           "query": query, "headers": dict(headers or {}),
                           "body": body or b""})
        for fragment in list(self.lose_next):
            if fragment in parts.path:
                self.lose_next.discard(fragment)
                raise ConnectionResetError("connection lost")
        for fragment, (status, data) in list(self.fail_next.items()):
            if fragment in parts.path:
                del self.fail_next[fragment]
                return self.answer(status, data, {"x-rate-limit-reset": "0"})
        form = dict(urllib.parse.parse_qsl((body or b"").decode(errors="ignore"))) \
            if isinstance(body, (bytes, bytearray)) else {}
        host, path = parts.netloc, parts.path
        # -------------------------------------------------- S3-compatible storage
        if host.endswith("storage.example.com"):
            assert "X-Amz-Signature" in query, "storage requests are signed"
            if method == "PUT":
                self.hosted[path] = len(body)
                return 200, {}, b""
            if method == "DELETE":
                self.hosted.pop(path, None)
                return 204, {}, b""
        # -------------------------------------------------- Instagram
        if host == "api.instagram.com" and path == "/oauth/access_token":
            return self.answer(200, {"data": [{"access_token": "IGSHORT-token-123",
                                               "user_id": IG_ID, "permissions":
                                               "instagram_business_basic,"
                                               "instagram_business_content_publish"}]})
        if host == "graph.instagram.com":
            if path == "/access_token":
                assert query["grant_type"] == "ig_exchange_token"
                return self.answer(200, {"access_token": "IGLONG-token-456",
                                         "token_type": "bearer", "expires_in": 5184000})
            if path == "/refresh_access_token":
                self.refreshes["ig"] += 1
                return self.answer(200, {"access_token": "IGLONG-token-789",
                                         "expires_in": 5184000})
            if path.endswith("/me"):
                return self.answer(200, {"user_id": IG_ID, "username": "gta_clips",
                                         "account_type": self.ig_account_type})
            if path.endswith(f"/{IG_ID}/media"):
                assert form["media_type"] == "REELS" and form["video_url"].startswith("https://")
                return self.answer(200, {"id": "C-1"})
            if path.endswith("/C-1"):
                state = self.ig_status.pop(0) if len(self.ig_status) > 1 else self.ig_status[0]
                return self.answer(200, {"status_code": state, "id": "C-1"})
            if path.endswith("/content_publishing_limit"):
                used, total = self.ig_quota
                return self.answer(200, {"data": [{"quota_usage": used,
                                                   "config": {"quota_total": total,
                                                              "quota_duration": 86400}}]})
            if path.endswith("/media_publish"):
                assert form["creation_id"] == "C-1"
                self.ig_status = ["PUBLISHED"]
                return self.answer(200, {"id": "M-1"})
            if path.endswith("/M-1"):
                return self.answer(200, {"permalink": "https://www.instagram.com/reel/AbC/"})
        # -------------------------------------------------- TikTok
        if host == "open.tiktokapis.com":
            if path == "/v2/oauth/token/":
                if form.get("grant_type") == "refresh_token":
                    self.refreshes["tt"] += 1
                    return self.answer(200, {"access_token": "TT-access-2",
                                             "refresh_token": "TT-refresh-2",
                                             "expires_in": 86400, "refresh_expires_in": 31536000,
                                             "open_id": "open-1", "scope": self.tt_scope})
                self.verifiers["tiktok"] = form.get("code_verifier")
                return self.answer(200, {"access_token": "TT-access-1",
                                         "refresh_token": "TT-refresh-1", "expires_in": 86400,
                                         "refresh_expires_in": 31536000, "open_id": "open-1",
                                         "scope": self.tt_scope})
            if path == "/v2/oauth/revoke/":
                return self.answer(200, {})
            ok = {"error": {"code": "ok", "message": ""}}
            if self.tt_error:
                code, self.tt_error = self.tt_error, None
                return self.answer(403 if "unaudited" in code else 429 if "rate" in code else 400,
                                   {"error": {"code": code, "message": code}})
            if path == "/v2/user/info/":
                return self.answer(200, {"data": {"user": {"display_name": "GTA Clips"}}, **ok})
            if path == "/v2/post/publish/creator_info/query/":
                return self.answer(200, {"data": {
                    "creator_nickname": "GTA Clips", "creator_username": "gtaclips",
                    "privacy_level_options": ["PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS",
                                              "SELF_ONLY"],
                    "comment_disabled": False, "duet_disabled": True, "stitch_disabled": False,
                    "max_video_post_duration_sec": 600}, **ok})
            if path in ("/v2/post/publish/inbox/video/init/", "/v2/post/publish/video/init/"):
                payload = json.loads(body)
                self.last_init = payload
                return self.answer(200, {"data": {"publish_id": "P-1",
                                                  "upload_url": "https://open-upload.tiktokapis.com/video/?upload_id=1"},
                                         **ok})
            if path == "/v2/post/publish/status/fetch/":
                state = self.tt_status.pop(0) if len(self.tt_status) > 1 else self.tt_status[0]
                data = {"status": state}
                if state == "PUBLISH_COMPLETE":
                    data["publicaly_available_post_id"] = [7300000000000000001]
                return self.answer(200, {"data": data, **ok})
        if host == "open-upload.tiktokapis.com" and method == "PUT":
            assert headers["Content-Range"].startswith("bytes ")
            return 201, {}, b""
        # -------------------------------------------------- X
        if host == "api.x.com":
            if path == "/2/oauth2/token":
                if form.get("grant_type") == "refresh_token":
                    self.refreshes["x"] += 1
                    return self.answer(200, {"access_token": "X-access-2",
                                             "refresh_token": "X-refresh-2", "expires_in": 7200,
                                             "scope": "tweet.read tweet.write users.read "
                                                      "media.write offline.access"})
                self.verifiers["x"] = form.get("code_verifier")
                return self.answer(200, {"access_token": "X-access-1",
                                         "refresh_token": "X-refresh-1", "expires_in": 7200,
                                         "scope": "tweet.read tweet.write users.read media.write "
                                                  "offline.access"})
            if path == "/2/oauth2/revoke":
                return self.answer(200, {"revoked": True})
            if path == "/2/users/me":
                return self.answer(200, {"data": {"id": "42", "username": "gtaclips",
                                                  "name": "GTA Clips"}})
            if path == "/2/media/upload/initialize":
                payload = json.loads(body)
                assert payload["media_category"] == "tweet_video"
                return self.answer(200, {"data": {"id": "777", "expires_after_secs": 86400}})
            if path == "/2/media/upload/777/append":
                assert b'name="segment_index"' in body and b'name="media"' in body
                return 204, {}, b""
            if path == "/2/media/upload/777/finalize":
                return self.answer(200, {"data": {"id": "777", "processing_info": {
                    "state": "pending", "check_after_secs": 1}}})
            if path == "/2/media/upload":
                assert query["command"] == "STATUS"
                state = self.x_processing.pop(0) if len(self.x_processing) > 1 \
                    else self.x_processing[0]
                return self.answer(200, {"data": {"id": "777", "processing_info": {
                    "state": state, "check_after_secs": 1}}})
            if path == "/2/tweets":
                status, data = self.x_post
                return self.answer(status, data)
        raise AssertionError(f"unexpected request {method} {url}")

    def count(self, fragment, method=None):
        return sum(1 for c in self.calls if fragment in c["host"] + c["path"]
                   and (method is None or c["method"] == method))


# ---------------------------------------------------------------- fixtures

@pytest.fixture
def social():
    return FakeSocial()


@pytest.fixture
def world(tmp_path, social):
    clock = Clock()
    google = FakeGoogle(clock)
    client = tmp_path / "client_secret_test.json"
    client.write_text(json.dumps(CLIENT))
    account = YouTubeAccount(tmp_path / "config", http=google, clock=clock)
    account.import_client(client)
    uploads = queue_for(account, clock)
    pub = Publisher(tmp_path / "projects", account, uploads, directory=tmp_path / "config",
                    http=social, clock=clock)
    pub.port = 8765
    native_routes(pub)
    pid, clip = clip_in(tmp_path / "projects")

    class World:
        pass
    w = World()
    w.__dict__.update(clock=clock, google=google, account=account, uploads=uploads, pub=pub,
                      pid=pid, clip=clip, social=social, tmp=tmp_path)
    return w


NATIVE_ROUTES = {"zero_cost": False, "instagram": "native", "tiktok": "native", "x": "native"}


def native_routes(pub):
    """These tests exercise the native adapters (the default routes are Rizamo
    for Instagram and manual export for TikTok and X; see test_rizamo.py). The
    native TikTok draft upload is disabled in the product and enabled here only
    to keep its adapter tested."""
    pub.tiktok_native_enabled = True
    pub.set_routes(NATIVE_ROUTES)


def clip_in(root, name="001-ab12-bank-heist.mp4", seconds=95.1, size=200_000, seed=1):
    state = projects.create_project(root, URL, {"min_len": 15})
    path = projects.project_path(root, state["id"])
    (path / "clips").mkdir(exist_ok=True)
    clip = path / "clips" / name
    clip.write_bytes(bytes((i * seed + 7) % 251 for i in range(size)))
    clip.with_suffix(".meta.json").write_text(json.dumps({
        "title": "Bank heist", "start": 0, "end": seconds,
        "render": {"verified": {"duration": seconds, "width": 1080, "height": 1920}}}))
    return state["id"], clip


def configure_all(pub):
    pub.configure("instagram", {"app_id": "1234567890", "app_secret": "ig-app-secret-xyz"})
    pub.configure("tiktok", {"client_key": "awtiktokkey", "client_secret": "tt-secret-abcdef"})
    pub.configure("x", {"client_id": "x-client-id", "client_secret": "x-client-secret-123",
                        "costs_acknowledged": True})
    pub.configure("media_host", {"endpoint": "https://storage.example.com", "bucket": "clips",
                                 "region": "auto", "access_key_id": "AKIDEXAMPLE",
                                 "secret_access_key": "s3-secret-key-abcdef", "url_hours": 6})


def connect(pub, platform):
    url = pub.connect(platform)
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    pub.finish(platform, query["state"], code="auth-code-1")
    return query


def connect_all(pub):
    configure_all(pub)
    for platform in ("instagram", "tiktok", "x"):
        connect(pub, platform)


def run_until_settled(pub, job_id, steps=30):
    for _ in range(steps):
        job = pub.queue.get(job_id)
        if job["state"] not in S.ACTIVE:
            return job
        pub.clock.advance(120)
        pub.queue.step(job_id)
    return pub.queue.get(job_id)


DESTS = {
    "youtube": {"platform": "youtube", "options": {"metadata": {
        "title": "Bank heist gone wrong", "description": "Police chase.",
        "hashtags": ["gta"], "privacy": "private"}}},
    "instagram": {"platform": "instagram", "options": {"caption": "Bank heist #gta",
                                                       "share_to_feed": True}},
    "tiktok": {"platform": "tiktok", "options": {"mode": "draft", "title": "Bank heist"}},
    "x": {"platform": "x", "options": {"text": "Bank heist gone wrong #gta"}},
}


# ---------------------------------------------------------------- connections

def test_every_platform_starts_with_an_actionable_state(world):
    conns = world.pub.connections()
    assert list(conns) == ["youtube", "instagram", "tiktok", "x"]
    assert conns["youtube"]["state"] == S.NOT_CONNECTED          # client file, no channel
    for platform in ("instagram", "tiktok", "x"):
        assert conns[platform]["state"] == S.NEEDS_CONFIGURATION
        assert conns[platform]["label"] == "Needs configuration"
        assert conns[platform]["can_publish"] is False and conns[platform]["reason"]
        assert conns[platform]["redirect_uri"] == \
            f"http://127.0.0.1:8765/oauth/{platform}/callback"
    assert conns["tiktok"]["direct_post"]["enabled"] is False
    assert "wide audience" in conns["tiktok"]["direct_post"]["reason"]
    assert "$0.015" in conns["x"]["cost"]["note"]


def test_instagram_oauth_account_discovery_and_long_lived_token(world, social):
    configure_all(world.pub)
    url = world.pub.connect("instagram")
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert url.startswith("https://www.instagram.com/oauth/authorize?")
    assert query["scope"] == "instagram_business_basic,instagram_business_content_publish"
    assert query["redirect_uri"] == "http://127.0.0.1:8765/oauth/instagram/callback"
    world.pub.finish("instagram", query["state"], code="c")
    conn = world.pub.connections()["instagram"]
    assert conn["state"] == S.CONNECTED and conn["account"]["name"] == "gta_clips"
    token = world.pub.vault.read("instagram", "token")
    assert token["access_token"] == "IGLONG-token-456", "the long-lived token is kept"
    with pytest.raises(ValueError, match="state"):
        world.pub.finish("instagram", query["state"], code="c")      # single use


def test_instagram_personal_accounts_are_not_eligible(world, social):
    configure_all(world.pub)
    social.ig_account_type = "PERSONAL"
    url = world.pub.connect("instagram")
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["state"]
    with pytest.raises(Exception, match="professional"):
        world.pub.finish("instagram", state, code="c")
    assert world.pub.connections()["instagram"]["state"] != S.CONNECTED


def test_instagram_needs_media_hosting_before_publishing(world):
    world.pub.configure("instagram", {"app_id": "1", "app_secret": "secret-123456"})
    connect(world.pub, "instagram")
    conn = world.pub.connections()["instagram"]
    assert conn["state"] == S.NEEDS_CONFIGURATION and "media hosting" in conn["reason"]
    result = world.pub.publish(world.pid, world.clip.name, [DESTS["instagram"]], confirm=True)
    assert result["results"]["instagram"]["queued"] is False
    assert world.pub.queue.jobs() == [], "nothing is uploaded without hosting"


def test_instagram_container_processing_publish_and_permalink(world, social):
    connect_all(world.pub)
    result = world.pub.publish(world.pid, world.clip.name, [DESTS["instagram"]], confirm=True)
    job = result["results"]["instagram"]["job"]
    assert job["state"] == S.READY
    world.pub.queue.step(job["id"])
    job = world.pub.queue.get(job["id"])
    assert job["state"] == S.PROCESSING and job["remote"]["container_id"] == "C-1"
    assert social.count("storage.example.com", "PUT") == 1
    hosted_url = job["remote"]["hosted_url"]
    assert "X-Amz-Signature" in hosted_url and "X-Amz-Expires=21600" in hosted_url
    assert "D:" not in hosted_url and "projects" not in hosted_url, "no local paths exposed"
    job = run_until_settled(world.pub, job["id"])
    assert job["state"] == S.PUBLISHED and job["label"] == "Published"
    assert job["result"] == {"post_id": "M-1", "url": "https://www.instagram.com/reel/AbC/",
                             "published_at": job["result"]["published_at"]}
    assert social.count("/media_publish") == 1 and social.count("/media", "POST") == 2
    assert social.count("storage.example.com", "DELETE") == 1 and not social.hosted, \
        "the hosted copy is deleted after publishing"


def test_instagram_publish_limit_is_respected(world, social):
    connect_all(world.pub)
    social.ig_quota = (50, 50)
    job = world.pub.publish(world.pid, world.clip.name, [DESTS["instagram"]],
                            confirm=True)["results"]["instagram"]["job"]
    for _ in range(3):
        world.pub.queue.step(job["id"])
    job = world.pub.queue.get(job["id"])
    assert job["state"] == S.RATE_LIMITED and "limit of 50" in job["detail"]
    assert social.count("/media_publish") == 0
    assert job["next_at"] > world.clock()


def test_instagram_lost_publish_answer_is_resolved_from_the_container(world, social):
    connect_all(world.pub)
    job = world.pub.publish(world.pid, world.clip.name, [DESTS["instagram"]],
                            confirm=True)["results"]["instagram"]["job"]
    world.pub.queue.step(job["id"])                 # container created
    world.pub.queue.step(job["id"])                 # FINISHED -> publish... answer lost
    social.ig_status = ["FINISHED"]
    social.lose_next.add("/media_publish")
    world.pub.queue.step(job["id"])
    job = world.pub.queue.get(job["id"])
    assert job["state"] in S.ACTIVE, "a lost answer is retried only after checking"
    social.ig_status = ["PUBLISHED"]                # it had gone through
    world.clock.advance(3600)
    job = run_until_settled(world.pub, job["id"])
    assert job["state"] == S.PUBLISHED and social.count("/media_publish") == 1


# ---------------------------------------------------------------- TikTok

def test_tiktok_oauth_uses_pkce_and_reads_the_creator(world, social):
    configure_all(world.pub)
    query = connect(world.pub, "tiktok")
    assert query["code_challenge_method"] == "S256"
    assert query["scope"] == "user.info.basic,video.upload", "no video.publish by default"
    verifier = social.verifiers["tiktok"]
    # Login Kit for Desktop: the challenge is the hex SHA-256 of the verifier.
    assert hashlib.sha256(verifier.encode()).hexdigest() == query["code_challenge"]
    conn = world.pub.connections()["tiktok"]
    assert conn["state"] == S.CONNECTED and conn["account"]["name"] == "GTA Clips"
    assert conn["mode"] == "draft" and conn["direct_post"]["enabled"] is False


def test_tiktok_without_upload_permission_is_pending_approval(world, social):
    configure_all(world.pub)
    social.tt_scope = "user.info.basic"
    connect(world.pub, "tiktok")
    conn = world.pub.connections()["tiktok"]
    assert conn["state"] == S.NEEDS_APPROVAL and conn["label"] == "Pending platform approval"
    assert conn["can_publish"] is False


def test_tiktok_draft_upload_is_never_called_published_until_tiktok_says_so(world, social):
    connect_all(world.pub)
    job = world.pub.publish(world.pid, world.clip.name, [DESTS["tiktok"]],
                            confirm=True)["results"]["tiktok"]["job"]
    world.pub.queue.step(job["id"])
    assert social.last_init == {"source_info": {"source": "FILE_UPLOAD", "video_size": 200_000,
                                                "chunk_size": 200_000, "total_chunk_count": 1}}
    assert social.count("open-upload.tiktokapis.com", "PUT") == 1
    world.pub.queue.step(job["id"])                 # PROCESSING_UPLOAD
    world.clock.advance(60)
    world.pub.queue.step(job["id"])                 # SEND_TO_USER_INBOX
    job = world.pub.queue.get(job["id"])
    assert job["state"] == S.AWAITING_USER
    assert job["label"] == "Awaiting the creator to complete publishing inside TikTok"
    assert "inbox" in job["detail"] and job["result"] == {}
    world.clock.advance(3600)
    world.pub.queue.process()                       # the creator posted it in TikTok
    job = world.pub.queue.get(job["id"])
    assert job["state"] == S.PUBLISHED and job["result"]["post_id"] == "7300000000000000001"


def test_tiktok_direct_post_stays_disabled_unless_the_app_is_audited(world, social):
    connect_all(world.pub)
    direct = {"platform": "tiktok", "options": {"mode": "direct", "title": "x",
                                                "privacy_level": "SELF_ONLY", "consent": True}}
    checks = world.pub.preflight(world.pid, world.clip.name, [direct])
    assert "wide audience" in checks["tiktok"][0]
    with pytest.raises(Exception, match="wide audience"):
        world.pub.adapters["tiktok"].creator_info()
    # an audited app that was granted video.publish
    world.pub.configure("tiktok", {"direct_post_audited": True})
    social.tt_scope = "user.info.basic,video.upload,video.publish"
    connect(world.pub, "tiktok")
    assert world.pub.connections()["tiktok"]["direct_post"]["enabled"] is True
    no_choice = {"platform": "tiktok", "options": {"mode": "direct", "title": "x",
                                                   "privacy_level": "", "consent": True}}
    problems = world.pub.preflight(world.pid, world.clip.name, [no_choice])["tiktok"]
    assert any("no default" in p for p in problems), "privacy has no default"
    no_consent = {"platform": "tiktok", "options": {**direct["options"], "consent": False}}
    assert any("Music Usage" in p for p in
               world.pub.preflight(world.pid, world.clip.name, [no_consent])["tiktok"])
    job = world.pub.publish(world.pid, world.clip.name, [direct],
                            confirm=True)["results"]["tiktok"]["job"]
    social.tt_error = "unaudited_client_can_only_post_to_private_accounts"
    world.pub.queue.step(job["id"])
    job = world.pub.queue.get(job["id"])
    assert job["state"] == S.FAILED and job["error_kind"] == "needs_approval"
    assert "not audited" in job["error"]


def test_tiktok_direct_post_sends_the_chosen_settings(world, social):
    connect_all(world.pub)
    world.pub.configure("tiktok", {"direct_post_audited": True})
    social.tt_scope = "user.info.basic,video.upload,video.publish"
    connect(world.pub, "tiktok")
    social.tt_status = ["PUBLISH_COMPLETE"]
    options = {"mode": "direct", "title": "Bank heist #gta", "privacy_level": "SELF_ONLY",
               "disable_comment": False, "disable_duet": True, "disable_stitch": False,
               "brand_organic": True, "brand_content": False, "consent": True}
    job = world.pub.publish(world.pid, world.clip.name, [{"platform": "tiktok",
                                                          "options": options}],
                            confirm=True)["results"]["tiktok"]["job"]
    job = run_until_settled(world.pub, job["id"])
    assert social.last_init["post_info"] == {
        "title": "Bank heist #gta", "privacy_level": "SELF_ONLY", "disable_comment": False,
        "disable_duet": True, "disable_stitch": False, "brand_content_toggle": False,
        "brand_organic_toggle": True}
    assert job["state"] == S.PUBLISHED


def test_tiktok_chunks_follow_the_media_transfer_rules():
    from publishing.tiktok import chunk_plan
    mb = 1024 * 1024
    assert chunk_plan(3 * mb) == (3 * mb, 1)            # under 5 MB: one chunk
    assert chunk_plan(8 * mb) == (8 * mb, 1)
    size, count = chunk_plan(95 * mb)
    assert size == 10 * mb and count == 9
    last = 95 * mb - size * (count - 1)
    assert 5 * mb <= size <= 64 * mb and last <= 128 * mb


# ---------------------------------------------------------------- X

def test_x_oauth_pkce_and_confidential_client(world, social):
    configure_all(world.pub)
    query = connect(world.pub, "x")
    assert query["scope"] == "tweet.read tweet.write users.read media.write offline.access"
    assert query["code_challenge_method"] == "S256"
    verifier = social.verifiers["x"]
    assert base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()) \
        .rstrip(b"=").decode() == query["code_challenge"]
    token_call = [c for c in social.calls if c["path"] == "/2/oauth2/token"][0]
    assert token_call["headers"]["Authorization"].startswith("Basic ")
    conn = world.pub.connections()["x"]
    assert conn["state"] == S.CONNECTED and conn["account"]["name"] == "gtaclips"


def test_x_needs_the_cost_acknowledgement(world):
    world.pub.configure("x", {"client_id": "x-client-id"})
    connect(world.pub, "x")
    conn = world.pub.connections()["x"]
    assert conn["state"] == S.NEEDS_CONFIGURATION and "charges" in conn["reason"]
    result = world.pub.publish(world.pid, world.clip.name, [DESTS["x"]], confirm=True)
    assert result["results"]["x"]["queued"] is False


def test_x_chunked_upload_processing_and_post(world, social):
    connect_all(world.pub)
    job = world.pub.publish(world.pid, world.clip.name, [DESTS["x"]],
                            confirm=True)["results"]["x"]["job"]
    job = run_until_settled(world.pub, job["id"])
    assert job["state"] == S.PUBLISHED
    assert job["result"]["post_id"] == "1900000000000000001"
    assert job["result"]["url"] == "https://x.com/gtaclips/status/1900000000000000001"
    paths = [c["path"] for c in social.calls if c["host"] == "api.x.com"]
    assert paths.index("/2/media/upload/initialize") < paths.index("/2/media/upload/777/append") \
        < paths.index("/2/media/upload/777/finalize") < paths.index("/2/tweets")
    post = [c for c in social.calls if c["path"] == "/2/tweets"][0]
    assert json.loads(post["body"]) == {"text": "Bank heist gone wrong #gta",
                                        "media": {"media_ids": ["777"]}}


def test_x_post_over_280_is_refused_before_upload(world, social):
    connect_all(world.pub)
    long = {"platform": "x", "options": {"text": "a" * 281}}
    result = world.pub.publish(world.pid, world.clip.name, [long], confirm=True)
    assert result["results"]["x"]["queued"] is False
    assert "281 of 280" in result["results"]["x"]["problems"][0]
    assert social.count("/2/media") == 0


def test_x_lost_post_answer_needs_attention_and_is_not_repeated(world, social):
    connect_all(world.pub)
    job = world.pub.publish(world.pid, world.clip.name, [DESTS["x"]],
                            confirm=True)["results"]["x"]["job"]
    social.lose_next.add("/2/tweets")
    job = run_until_settled(world.pub, job["id"])
    assert job["state"] == S.NEEDS_ATTENTION and "may or may not" in job["error"]
    world.pub.queue.process()
    assert social.count("/2/tweets") == 1, "never re-posted automatically"
    with pytest.raises(ValueError, match="Check the platform"):
        world.pub.retry(job["id"])
    world.pub.retry(job["id"], confirm_checked=True)
    job = run_until_settled(world.pub, job["id"])
    assert job["state"] == S.PUBLISHED and social.count("/2/tweets") == 2
    assert social.count("/2/media/upload/initialize") == 1, "the media is not uploaded again"


def test_x_rate_limit_is_waited_out_without_posting_twice(world, social):
    connect_all(world.pub)
    job = world.pub.publish(world.pid, world.clip.name, [DESTS["x"]],
                            confirm=True)["results"]["x"]["job"]
    social.fail_next["/2/tweets"] = (429, {"title": "Too Many Requests"})
    for _ in range(6):
        if world.pub.queue.get(job["id"])["state"] == S.RATE_LIMITED:
            break
        world.pub.queue.step(job["id"])
    job = world.pub.queue.get(job["id"])
    assert job["state"] == S.RATE_LIMITED and job["next_at"] > world.clock()
    world.pub.queue.process()                        # not due yet: nothing is sent
    assert social.count("/2/tweets") == 1
    world.clock.advance(3600)
    job = run_until_settled(world.pub, job["id"])
    assert job["state"] == S.PUBLISHED and social.count("/2/tweets") == 2


def test_x_out_of_credits_fails_clearly(world, social):
    connect_all(world.pub)
    social.x_post = (402, {"title": "Payment Required"})
    job = world.pub.publish(world.pid, world.clip.name, [DESTS["x"]],
                            confirm=True)["results"]["x"]["job"]
    job = run_until_settled(world.pub, job["id"])
    assert job["state"] == S.FAILED and "no API credits" in job["error"]


# ---------------------------------------------------------------- tokens

def test_expired_tokens_are_refreshed_and_rotated(world, social):
    connect_all(world.pub)
    world.clock.advance(3 * 3600)                    # X token (2 h) and margin passed
    assert world.pub.adapters["x"].access_token() == "X-access-2"
    assert world.pub.vault.read("x", "token")["refresh_token"] == "X-refresh-2"
    world.clock.advance(2 * 86400)                   # TikTok token (24 h)
    assert world.pub.adapters["tiktok"].access_token() == "TT-access-2"
    assert world.pub.vault.read("tiktok", "token")["refresh_token"] == "TT-refresh-2"
    world.clock.advance(45 * 86400)                  # Instagram: < 20 days left, > 24 h old
    assert world.pub.adapters["instagram"].access_token() == "IGLONG-token-789"
    assert social.refreshes == {"ig": 1, "tt": 1, "x": 1}


def test_expired_instagram_token_asks_to_connect_again(world):
    connect_all(world.pub)
    world.clock.advance(61 * 86400)
    conn = world.pub.connections()["instagram"]
    assert conn["state"] == S.NOT_CONNECTED and "expired" in conn["reason"]


def test_disconnect_revokes_and_deletes(world, social):
    connect_all(world.pub)
    assert world.pub.disconnect("x")["revoked"] is True
    assert world.pub.disconnect("tiktok")["revoked"] is True
    assert world.pub.disconnect("instagram")["revoked"] is False   # no revoke API
    for platform in ("instagram", "tiktok", "x"):
        assert world.pub.vault.read(platform, "token") == {}
        assert world.pub.connections()[platform]["state"] == S.NOT_CONNECTED


# ---------------------------------------------------------------- YouTube

def test_youtube_goes_through_the_existing_upload_queue(world):
    sign_in(world.account, world.google)
    result = world.pub.publish(world.pid, world.clip.name, [DESTS["youtube"]], confirm=True)
    job = result["results"]["youtube"]["job"]
    world.pub.queue.step(job["id"])
    [entry] = world.uploads.entries()
    assert entry["state"] == "queued" and entry["approved_at"], "approved by the Publish confirm"
    assert entry["metadata"]["title"] == "Bank heist gone wrong"
    job = world.pub.queue.get(job["id"])
    assert job["state"] == S.QUEUED and job["label"] == "Queued", "not sending anything yet"
    world.uploads.process()                          # the existing worker uploads it
    world.clock.advance(10)
    job = world.pub.queue.step(job["id"])
    assert job["state"] == S.PROCESSING, "YouTube has the file, not yet the finished video"
    world.uploads.check_processing()
    job = run_until_settled(world.pub, job["id"])
    entry = world.uploads.entries()[0]
    assert entry["state"] == "uploaded" and len(world.google.inserts) == 1
    assert job["state"] == S.PUBLISHED and job["result"]["post_id"] == entry["video_id"]
    assert job["result"]["url"] == entry["url"]


def test_youtube_never_uploads_a_clip_twice(world):
    sign_in(world.account, world.google)
    world.uploads.draft(world.pid, world.clip, {"title": "Old", "description": ""})
    entry = world.uploads.entries()[0]
    world.uploads._save([{**entry, "state": "uploaded", "video_id": "v0",
                          "url": "https://youtube.com/shorts/v0"}])
    job = world.pub.publish(world.pid, world.clip.name, [DESTS["youtube"]],
                            confirm=True)["results"]["youtube"]["job"]
    job = run_until_settled(world.pub, job["id"])
    assert job["state"] == S.FAILED and "not uploaded twice" in job["error"]
    assert "shorts/v0" in job["error"]


# ---------------------------------------------------------------- the queue

def test_all_four_platforms_together_and_independent(world, social):
    connect_all(world.pub)
    sign_in(world.account, world.google)
    social.x_post = (403, {"detail": "You are not permitted to perform this action."})
    result = world.pub.publish(world.pid, world.clip.name, list(DESTS.values()), confirm=True)
    assert all(r["queued"] for r in result["results"].values())
    for _ in range(12):
        world.clock.advance(120)
        world.pub.queue.process()
        world.uploads.process()
        world.uploads.check_processing()
    states = {j["platform"]: j["state"] for j in world.pub.jobs_for(world.pid, world.clip.name)}
    assert states == {"youtube": S.PUBLISHED, "instagram": S.PUBLISHED,
                      "tiktok": S.PUBLISHED, "x": S.FAILED}
    # retrying X does not touch the others
    social.x_post = (201, {"data": {"id": "1900000000000000002"}})
    x_job = [j for j in world.pub.jobs_for(world.pid, world.clip.name) if j["platform"] == "x"][0]
    world.pub.retry(x_job["id"])
    run_until_settled(world.pub, x_job["id"])
    assert social.count("/media_publish") == 1 and len(world.google.inserts) == 1
    assert social.count("/v2/post/publish/inbox/video/init/") == 1


def test_duplicate_requests_return_the_existing_job(world, social):
    connect_all(world.pub)
    first = world.pub.publish(world.pid, world.clip.name, [DESTS["x"]], confirm=True)
    second = world.pub.publish(world.pid, world.clip.name, [DESTS["x"]], confirm=True)
    assert second["results"]["x"]["duplicate"] is True and second["results"]["x"]["queued"] is False
    assert second["results"]["x"]["job"]["id"] == first["results"]["x"]["job"]["id"]
    assert len(world.pub.queue.jobs()) == 1
    run_until_settled(world.pub, first["results"]["x"]["job"]["id"])
    third = world.pub.publish(world.pid, world.clip.name, [DESTS["x"]], confirm=True)
    assert third["results"]["x"]["duplicate"] is True, "a published clip is not posted again"


def test_publishing_needs_explicit_confirmation(world):
    connect_all(world.pub)
    with pytest.raises(ValueError, match="confirmation"):
        world.pub.publish(world.pid, world.clip.name, [DESTS["x"]])
    assert world.pub.queue.jobs() == []


def test_jobs_resume_after_a_restart_from_the_last_confirmed_step(world, social, tmp_path):
    connect_all(world.pub)
    job = world.pub.publish(world.pid, world.clip.name, [DESTS["instagram"]],
                            confirm=True)["results"]["instagram"]["job"]
    world.pub.queue.step(job["id"])                  # hosted + container created
    restarted = Publisher(tmp_path / "projects", world.account, world.uploads,
                          directory=tmp_path / "config", http=social, clock=world.clock)
    job = run_until_settled(restarted, job["id"])
    assert job["state"] == S.PUBLISHED
    containers = [c for c in social.calls
                  if c["method"] == "POST" and c["path"].endswith(f"/{IG_ID}/media")]
    assert len(containers) == 1, "no second container"
    assert social.count("storage.example.com", "PUT") == 1, "no second upload"


# ---------------------------------------------------------------- secrets

SECRETS = ("ig-app-secret-xyz", "tt-secret-abcdef", "x-client-secret-123",
           "s3-secret-key-abcdef", "IGLONG-token-456", "TT-access-1", "TT-refresh-1",
           "X-access-1", "X-refresh-1")


def test_secrets_stay_in_the_encrypted_vault(world, tmp_path):
    connect_all(world.pub)
    job = world.pub.publish(world.pid, world.clip.name, [DESTS["x"]],
                            confirm=True)["results"]["x"]["job"]
    run_until_settled(world.pub, job["id"])
    overview = json.dumps(world.pub.overview())
    jobs = (tmp_path / "config" / "publishing" / "jobs.json").read_text()
    project = "".join(p.read_text(errors="ignore") for p in (tmp_path / "projects").rglob("*")
                      if p.is_file() and p.suffix in (".json", ".txt", ".log"))
    for secret in SECRETS:
        assert secret not in overview and secret not in jobs and secret not in project
    import sys
    if sys.platform == "win32":
        for file in (tmp_path / "config" / "publishing").glob("*.bin"):
            raw = file.read_bytes()
            assert raw.startswith(b"DPAPI1") and not any(s.encode() in raw for s in SECRETS)
    shown = world.pub.connections()["x"]["app"]
    assert shown["client_secret"].startswith("••••") and shown["client_secret"].endswith("-123")


def test_errors_never_echo_tokens():
    assert transport.redact("bad token IGLONG-token-456 here", "IGLONG-token-456") == \
        "bad token [redacted] here"


def test_vault_keeps_secrets_when_a_form_leaves_them_empty(tmp_path):
    vault = Vault(tmp_path)
    vault.update("x", "app", {"client_id": "a", "client_secret": "keep-me-123"})
    vault.update("x", "app", {"client_id": "b", "client_secret": ""})
    assert vault.read("x", "app") == {"client_id": "b", "client_secret": "keep-me-123"}


# ---------------------------------------------------------------- media hosting

def test_hosting_config_is_validated(world):
    with pytest.raises(ValueError, match="https"):
        world.pub.configure("media_host", {"endpoint": "http://insecure.example.com"})
    with pytest.raises(ValueError, match="prefix"):
        world.pub.configure("media_host", {"endpoint": "https://s.example.com",
                                           "prefix": "../other"})


def test_old_hosted_copies_are_swept(world, social):
    configure_all(world.pub)
    hosted = world.pub.host.upload(world.clip, "job-x")
    assert social.hosted and world.pub.host.status()["hosted_now"] == 1
    assert hosted["key"].startswith("chopify-temp/") and world.clip.stem not in hosted["key"]
    world.clock.advance(25 * 3600)
    assert world.pub.host.sweep(active_jobs={"job-x"}) == 1
    assert not social.hosted and world.pub.host.status()["hosted_now"] == 0


def test_presigned_urls_match_the_aws_example():
    import datetime
    url = presign({"endpoint": "https://s3.amazonaws.com", "bucket": "examplebucket",
                   "region": "us-east-1", "access_key_id": "AKIAIOSFODNN7EXAMPLE",
                   "secret_access_key": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                   "virtual_host": True}, "GET", "test.txt", 86400,
                  datetime.datetime(2013, 5, 24, tzinfo=datetime.timezone.utc))
    assert url.endswith("aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404")


# ---------------------------------------------------------------- network guard

def test_the_real_network_is_blocked_in_tests():
    with pytest.raises(AssertionError, match="reach the network"):
        transport.request("GET", "https://graph.instagram.com/me")


# ---------------------------------------------------------------- Studio routes

@pytest.fixture
def studio(tmp_path, social, monkeypatch):
    monkeypatch.setattr(transport, "default", social)
    httpd = dashboard.make_server(tmp_path / "projects", port=0)
    native_routes(httpd.app.publisher)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    httpd.base = f"http://127.0.0.1:{httpd.server_port}"
    yield httpd
    httpd.shutdown()


def call(studio, path, data=None, raw=False):
    request = urllib.request.Request(studio.base + path)
    if data is not None:
        request.data = json.dumps(data).encode()
        request.add_header("Content-Type", "application/json")
        request.add_header("X-Chopify-Token", studio.app.token)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read()
            return response.status, (body if raw else json.loads(body))
    except urllib.error.HTTPError as error:
        body = error.read()
        return error.code, (body if raw else json.loads(body))


def test_studio_oauth_callback_checks_state_and_keeps_tokens_server_side(studio, social):
    status, _ = call(studio, "/api/publishing/x/configure", {"values": {
        "client_id": "x-client-id", "client_secret": "x-client-secret-123",
        "costs_acknowledged": True}})
    assert status == 200
    status, data = call(studio, "/api/publishing/x/connect", {})
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(data["url"]).query))
    assert query["redirect_uri"] == f"{studio.base}/oauth/x/callback"
    status, page = call(studio, f"/oauth/x/callback?state=forged&code=c", raw=True)
    assert status == 400 and b"did not match" in page
    status, page = call(studio, f"/oauth/x/callback?state={query['state']}&code=c", raw=True)
    assert status == 200 and b"Connected" in page
    status, overview = call(studio, "/api/publishing")
    text = json.dumps(overview)
    assert overview["connections"]["x"]["state"] == S.CONNECTED
    assert "X-access-1" not in text and "x-client-secret-123" not in text


def test_studio_publish_route_requires_confirmation_and_the_token(studio, social):
    pid, clip = clip_in(studio.app.root)
    status, data = call(studio, "/api/publishing/publish", {
        "project_id": pid, "clip": clip.name, "destinations": [DESTS["x"]]})
    assert status == 400 and "confirmation" in data["error"]
    request = urllib.request.Request(studio.base + "/api/publishing/publish", data=json.dumps({
        "project_id": pid, "clip": clip.name, "destinations": [DESTS["x"]], "confirm": True
    }).encode(), headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as caught:
        urllib.request.urlopen(request, timeout=10)
    assert caught.value.code == 403


def test_manual_export_fallback_still_works_and_stays_separate(studio, social):
    import share
    pid, clip = clip_in(studio.app.root)
    result = studio.app.share_prepare(pid, clip.name, ["instagram", "tiktok", "x"],
                                      {"title": "Bank heist", "caption": "", "hashtags": []})
    assert {r["status"] for r in result["results"].values()} == {"ready"}
    assert studio.app.publisher.queue.jobs() == [], "an export package is not a publish job"
    readme = (Path(result["results"]["x"]["folder"]) / "README.txt").read_text()
    assert "manual export" in readme and "has not posted" in readme
    assert share.PLATFORMS["instagram"]["after"].startswith("Manual fallback")
