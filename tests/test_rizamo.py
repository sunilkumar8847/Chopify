"""Instagram through Rizamo's free plan; TikTok and X as manual exports.

A fake Rizamo API (https://docs.rizamo.com/) only: no test reaches Rizamo,
Instagram, TikTok or X, publishes anything or connects an account.
"""
import json
import os
import threading
import urllib.parse
from pathlib import Path

import pytest

import dashboard
from publishing import status as S
from publishing import transport
from publishing.base import NotConnected, NotEligible, PublishError, RateLimited
from publishing.rizamo import TIKTOK_MANUAL, RizamoChannel
from test_publishing import (DESTS, FakeSocial, call, clip_in, run_until_settled,  # noqa: F401
                             world)

KEY = "rz_live_TESTKEY0123456789abcdef"
IG_ACC = {"id": "acc_ig1", "profileId": "prof_1", "network": "instagram",
          "handle": "gta_clips", "name": "GTA Clips", "status": "connected",
          "billing": "active", "connectionId": "conn_ig"}
IG_OTHER = {**IG_ACC, "id": "acc_ig2", "handle": "someone_else", "connectionId": "conn_ig2"}
TT_ACC = {"id": "acc_tt1", "profileId": "prof_1", "network": "tiktok",
          "handle": "gtaclips", "name": "GTA Clips", "status": "connected",
          "billing": "active", "connectionId": "conn_tt"}
FB_ACC = {**IG_ACC, "id": "acc_fb1", "network": "facebook", "connectionId": "conn_fb"}
PART = 64 * 1024 * 1024


class FakeRizamo(FakeSocial):
    """FakeSocial plus api.rizamo.com and its signed upload host."""

    def __init__(self):
        super().__init__()
        self.accounts = []
        self.media, self.posts, self.idem = {}, {}, {}
        self.validate = {"ok": True, "problems": [], "warnings": []}
        self.outcome = ["publishing", "published"]       # target statuses after publish
        self.put_status = []                             # statuses for the next PUTs
        self.lose = set()                                # path: done, answer lost (once)
        self.fail = {}                                   # path: refused before it runs (once)
        self.fail_after = {}                             # path: done, then 5xx (once)
        self.down = set()                                # path: always 503
        self.fail_media = 0                              # first N media fail processing
        self.media_delay = 0                             # GETs before a media is ready
        self.on_post = None                              # hook after POST /posts
        self.hidden_lookups = 0                          # first N lists miss new posts
        self.multipart = False
        self.links = []

    def __call__(self, method, url, headers=None, body=None, timeout=None):
        parts = urllib.parse.urlsplit(url)
        if parts.netloc == "uploads.rizamo.example":
            return self.part(method, parts, headers or {}, body)
        if parts.netloc != "api.rizamo.com":
            return super().__call__(method, url, headers, body, timeout)
        query = dict(urllib.parse.parse_qsl(parts.query))
        path = parts.path
        self.calls.append({"method": method, "host": parts.netloc, "path": path,
                           "query": query, "headers": dict(headers or {}),
                           "body": body or b""})
        assert path.startswith("/v1/")
        if (headers or {}).get("Authorization") != f"Bearer {KEY}":
            return self.answer(401, {"error": {"code": "unauthorized",
                                               "message": "Invalid API key"},
                                     "requestId": "req_1"})
        if path in self.down:
            return self.answer(503, {"error": {"code": "unavailable", "message": "down"}})
        if path in self.fail:
            status, data = self.fail.pop(path)
            return self.answer(status, data, {"retry-after": "7"})
        key = (headers or {}).get("Idempotency-Key")
        if method == "POST" and key and key in self.idem:
            return self.idem[key]
        answer = self.route(method, path[3:], query, json.loads(body) if body else None)
        if path in self.fail_after:                     # done, but a 5xx (never kept)
            status = self.fail_after.pop(path)
            return self.answer(status, {"error": {"code": "internal", "message": "oops"}})
        if method == "POST" and key and answer[0] < 500 and answer[0] not in (409, 429):
            self.idem[key] = answer
        if path in self.lose:
            self.lose.discard(path)
            raise ConnectionResetError("answer lost")
        return answer

    def forget_keys(self):
        """More than 24 hours later: Rizamo no longer keeps the answers."""
        self.idem.clear()

    def route(self, method, path, query, payload):
        if path == "/profiles":
            return self.answer(200, {"items": [{"id": "prof_1", "name": "Chopify"}]})
        if path == "/accounts" and method == "GET":
            return self.answer(200, {"items": self.accounts, "nextCursor": None})
        if path.startswith("/connect/"):
            self.links.append((path.split("/")[2], query))
            return self.answer(200, {"url": "https://app.rizamo.com/api/connect/link/lnk_1",
                                     "expiresAt": "2026-12-07T10:30:00.000Z",
                                     "profile": {"id": "prof_1", "name": "Chopify"}})
        if path.startswith("/accounts/") and method == "DELETE":
            ident = path.split("/")[2]
            self.accounts = [a for a in self.accounts if a["id"] != ident]
            return self.answer(200, {"id": ident, "posts": {"published": {"posts": 0}}})
        if path == "/media" and method == "POST":
            assert payload["contentType"] == "video/mp4" and payload["profileId"] == "prof_1"
            ident = f"med_{len(self.media) + 1}"
            size = payload["size"]
            sizes = [PART] * (size // PART) + ([size % PART] if size % PART else []) \
                if self.multipart else [size]
            self.media[ident] = {"id": ident, "status": "uploading", "size": size,
                                 "received": 0, "type": "video", "gets": 0,
                                 "fail": len(self.media) < self.fail_media}
            upload = {"parts": [{"url": f"https://uploads.rizamo.example/{ident}/{i}?sig=S1",
                                 "method": "PUT", "headers": {"content-type": "video/mp4"},
                                 "size": n} for i, n in enumerate(sizes)],
                      "complete": ({"url": f"https://api.rizamo.com/v1/media/{ident}/complete",
                                    "method": "POST"} if self.multipart else None),
                      "expiresAt": "2026-12-07T16:00:00.000Z"}
            return self.answer(201, {"media": self.media_view(ident), "upload": upload})
        if path.startswith("/media/") and path.endswith("/complete"):
            media = self.media[path.split("/")[2]]
            assert media["received"] == media["size"]
            media["status"] = "ready"
            return self.answer(200, self.media_view(media["id"]))
        if path.startswith("/media/"):
            media = self.media[path.split("/")[2]]
            media["gets"] += 1
            if media["status"] == "ready" and media["fail"]:
                media["status"] = "failed"
            view = self.media_view(media["id"])
            if media["gets"] <= self.media_delay and view["status"] == "ready":
                view["status"] = "uploading"
            return self.answer(200, view)
        if path == "/posts/validate":
            self.check_body(payload)
            return self.answer(200, {**self.validate, "targets": []})
        if path == "/posts" and method == "GET":
            assert query.get("accountId") and query.get("from")
            if self.hidden_lookups:
                self.hidden_lookups -= 1
                return self.answer(200, {"items": [], "nextCursor": None})
            items = [self.public(i) for i in self.posts
                     if any(t["accountId"] == query["accountId"]
                            for t in self.posts[i]["targets"])]
            return self.answer(200, {"items": items, "nextCursor": None})
        if path == "/posts" and method == "POST":
            self.check_body(payload)
            assert payload["status"] == "draft", "created as a draft, published separately"
            ident = f"post_{len(self.posts) + 1}"
            self.posts[ident] = {"id": ident, "status": "draft", "payload": payload,
                                 "media": list(payload["mediaIds"]),
                                 "targets": [{"accountId": t["accountId"], "status": "pending",
                                              "url": None, "error": None}
                                             for t in payload["targets"]], "plan": []}
            if self.on_post:
                self.on_post()
            return self.answer(201, self.public(ident))
        if path.endswith("/publish"):
            post = self.posts[path.split("/")[2]]
            post["status"], post["plan"] = "scheduled", list(self.outcome)
            for t in post["targets"]:
                if t["status"] in ("pending", "failed"):       # Rizamo: failed ones only
                    t["status"] = "publishing"
            return self.answer(200, self.public(post["id"]))
        if path.startswith("/posts/"):
            post = self.posts[path.split("/")[2]]
            if post["plan"]:
                state = post["plan"].pop(0)
                for t in post["targets"]:
                    t["status"] = state
                    if state == "published":
                        t["url"] = f"https://www.instagram.com/reel/{post['id']}/"
                        post["status"] = "published"
                    if state == "failed":
                        t["error"] = {"code": "network_refused",
                                      "message": "The network refused the video"}
            return self.answer(200, self.public(post["id"]))
        raise AssertionError(f"unexpected Rizamo request {method} {path}")

    def media_view(self, ident):
        m = self.media[ident]
        return {k: m[k] for k in ("id", "status", "size", "type")}

    def check_body(self, payload):
        assert payload["profileId"] == "prof_1" and payload["mediaIds"]
        assert all(self.media[m]["status"] == "ready" for m in payload["mediaIds"])
        self.last_body = payload

    def public(self, ident):
        post = self.posts[ident]
        return {"id": ident, "status": post["status"], "targets": post["targets"],
                "media": [{"id": m, "type": "video"} for m in post["media"]]}

    def part(self, method, parts, headers, body):
        self.calls.append({"method": method, "host": parts.netloc, "path": parts.path,
                           "query": {}, "headers": dict(headers), "body": b""})
        assert "Authorization" not in headers, "signed links never get the API key"
        assert headers["content-type"] == "video/mp4"
        assert int(headers["Content-Length"]) == len(body)
        if self.put_status:
            return self.put_status.pop(0), {}, b""
        media = self.media[parts.path.split("/")[1]]
        media["received"] += len(body)
        if not self.multipart and media["received"] == media["size"]:
            media["status"] = "ready"
        return 200, {}, b""

    def rz(self, fragment, method=None):
        return [c for c in self.calls if c["host"] == "api.rizamo.com" and fragment in c["path"]
                and (method is None or c["method"] == method)]

    def lookups(self):
        """GET /v1/posts (the list), not GET /v1/posts/{id}."""
        return [c for c in self.calls if c["path"] == "/v1/posts" and c["method"] == "GET"]

    def published(self):
        return [p for p in self.posts.values()
                if any(t["status"] == "published" for t in p["targets"])]


@pytest.fixture
def social():
    return FakeRizamo()


def zero_cost(pub):
    """The product defaults (the shared world fixture pins native routes)."""
    pub.tiktok_native_enabled = False
    pub.vault.delete("routing", "app")


@pytest.fixture
def rz(world, social):
    """Default routes, Rizamo key saved, Instagram connected (plus a TikTok
    account that counts toward the 2 free accounts but is never published to)."""
    zero_cost(world.pub)
    social.accounts = [dict(IG_ACC), dict(TT_ACC)]
    world.pub.configure("rizamo", {"api_key": KEY})
    return world


IG = {"platform": "instagram", "options": {"caption": "Bank heist #gta", "share_to_feed": True}}
TT = {"platform": "tiktok", "options": {
    "mode": "direct", "title": "Bank heist", "privacy_level": "everyone",
    "disable_comment": True, "disable_duet": True, "disable_stitch": True,
    "brand_organic": False, "brand_content": False, "ai_generated": False, "consent": True}}


def publish(w, dest=IG, clip=None, token=None):
    """Review then publish, as Studio does; returns that destination's result."""
    clip = clip or w.clip
    if token is None:
        token = w.pub.review(w.pid, clip.name, [dest])["review_token"]
    return w.pub.publish(w.pid, clip.name, [dest], confirm=True,
                         review_token=token)["results"][dest["platform"]]


def step(w, job_id, seconds=120):
    w.clock.advance(seconds)
    return w.pub.queue.step(job_id)


def assert_nothing_sent(social):
    assert not social.rz("/media", "POST") and not social.rz("/posts", "POST")


# ---------------------------------------------------------------- routes and costs

def test_default_routes_are_zero_cost(world):
    zero_cost(world.pub)
    assert world.pub.routes() == {"instagram": "rizamo", "tiktok": "manual", "x": "manual",
                                  "zero_cost": True}
    conns = world.pub.connections()
    assert conns["instagram"]["provider"] == "rizamo"
    for p in ("tiktok", "x"):
        assert conns[p]["provider"] == "manual" and conns[p]["can_publish"] is False
    assert conns["tiktok"]["reason"] == TIKTOK_MANUAL
    assert conns["youtube"].get("provider") is None, "YouTube is unchanged"
    with pytest.raises(ValueError, match="zero-cost"):
        world.pub.set_routes({"x": "native"})
    with pytest.raises(ValueError, match="manual export"):
        world.pub.set_routes({"tiktok": "rizamo"})
    with pytest.raises(ValueError, match="disabled"):
        world.pub.set_routes({"tiktok": "native", "zero_cost": False})
    # an older saved choice cannot bring TikTok back to an automated route
    world.pub.vault.update("routing", "app", {"tiktok": "rizamo"})
    assert world.pub.routes()["tiktok"] == "manual"
    world.pub.vault.update("routing", "app", {"tiktok": "native", "zero_cost": False})
    assert world.pub.routes()["tiktok"] == "manual"


def test_x_is_blocked_server_side_in_zero_cost_mode(rz, social):
    problems = rz.pub.preflight(rz.pid, rz.clip.name, [DESTS["x"]])["x"]
    assert len(problems) == 1 and "Zero-cost mode" in problems[0]
    result = publish(rz, DESTS["x"])
    assert result["queued"] is False and "manual export" in result["problems"][0]
    # Even a job that is already in the queue (forged, or from before) never runs.
    job = rz.pub.queue.submit("x", rz.pid, rz.clip.name, rz.clip, {}, {"text": "t",
                              "provider": "native"})
    job = rz.pub.queue.step(job["id"])
    assert job["state"] == S.FAILED and "Zero-cost" in job["error"]
    assert not [c for c in social.calls if c["host"] == "api.x.com"]
    assert not social.rz("/posts")


@pytest.mark.parametrize("provider", ["rizamo", "native", "manual", None])
def test_tiktok_never_reaches_an_automated_endpoint(rz, social, provider):
    problems = rz.pub.preflight(rz.pid, rz.clip.name, [TT])["tiktok"]
    assert len(problems) == 1 and TIKTOK_MANUAL in problems[0]
    result = publish(rz, TT)
    assert result["queued"] is False and TIKTOK_MANUAL in result["problems"][0]
    # A job already in the queue (forged, or queued by an older version) is refused
    # by the server; it never falls back to another automated route.
    options = {**TT["options"], "locked_account_id": "acc_tt1"}
    if provider:
        options["provider"] = provider
    job = rz.pub.queue.submit("tiktok", rz.pid, rz.clip.name, rz.clip,
                              {"id": "acc_tt1", "name": "gtaclips"}, options)
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.FAILED
    assert "Rizamo" in job["error"] or "manual export" in job["error"]
    assert_nothing_sent(social)
    assert not [c for c in social.calls if "tiktok" in c["host"]]
    with pytest.raises(NotEligible, match="manual export"):
        rz.pub.rizamo_connect("tiktok")
    with pytest.raises(ValueError):
        RizamoChannel(rz.pub.rizamo, "tiktok")
    with pytest.raises(ValueError, match="manual export"):
        rz.pub.adapters["tiktok"].creator_info()


def test_manual_export_works_for_tiktok_and_x(tmp_path, social, monkeypatch):
    monkeypatch.setattr(transport, "default", social)
    httpd = dashboard.make_server(tmp_path / "projects", port=0)
    try:
        pid, clip = clip_in(httpd.app.root)
        result = httpd.app.share_prepare(pid, clip.name, ["tiktok", "x"], {
            "title": "Bank heist", "caption": "", "hashtags": []})
        for platform in ("tiktok", "x"):
            assert result["results"][platform]["status"] == "ready"
            readme = (Path(result["results"][platform]["folder"]) / "README.txt").read_text(
                encoding="utf-8")
            assert "manual export" in readme and "has not posted" in readme
        tiktok = (Path(result["results"]["tiktok"]["folder"]) / "README.txt").read_text(
            encoding="utf-8")
        assert "tiktok.com/upload" in tiktok and "Who can watch" in tiktok
        assert httpd.app.publisher.queue.jobs() == [] and social.calls == []
    finally:
        httpd.server_close()
        httpd.app.close()


# ---------------------------------------------------------------- API key and accounts

def test_api_key_is_validated_before_it_is_saved(world, social):
    with pytest.raises(ValueError, match="rz_"):
        world.pub.configure("rizamo", {"api_key": "not-a-key"})
    with pytest.raises(NotConnected, match="refused the API key"):
        world.pub.configure("rizamo", {"api_key": "rz_live_WRONGKEY000000000"})
    assert not world.pub.vault.read("rizamo", "app")
    status = world.pub.configure("rizamo", {"api_key": KEY})
    assert status["configured"] and status["api_key"].endswith(KEY[-4:])
    assert KEY not in json.dumps(world.pub.overview())
    assert status["profile_id"] == "prof_1"
    world.pub.configure("rizamo", {"api_key": "", "profile_id": "prof_1"})
    assert world.pub.vault.read("rizamo", "app")["api_key"] == KEY, "empty keeps the key"


def test_accounts_are_discovered_with_their_identity(rz):
    st = rz.pub.overview()["rizamo"]
    assert st["accounts"]["instagram"]["handle"] == "gta_clips"
    assert st["accounts"]["tiktok"]["handle"] == "gtaclips", "shown and counted"
    assert st["account_count"] == 2 and st["max_accounts"] == 2 and st["free_plan"] is True
    conns = rz.pub.connections()
    assert conns["instagram"]["state"] == S.CONNECTED
    assert conns["instagram"]["account"] == {"id": "acc_ig1", "name": "gta_clips"}
    assert conns["tiktok"]["provider"] == "manual"


def test_connect_link_only_for_instagram(world, social):
    zero_cost(world.pub)
    world.pub.configure("rizamo", {"api_key": KEY})
    link = world.pub.rizamo_connect("instagram")
    assert link["url"].startswith("https://app.rizamo.com/")
    assert social.links == [("instagram", {"profileId": "prof_1"})]
    with pytest.raises(NotEligible, match="manual export"):
        world.pub.rizamo_connect("tiktok")
    with pytest.raises(ValueError, match="only Instagram"):
        world.pub.rizamo_connect("x")
    assert len(social.links) == 1


def test_two_free_accounts_and_no_third(world, social):
    zero_cost(world.pub)
    social.accounts = [dict(FB_ACC)]
    world.pub.configure("rizamo", {"api_key": KEY})
    world.pub.rizamo_connect("instagram")                    # second account: allowed
    social.accounts = [dict(FB_ACC), dict(IG_ACC)]
    with pytest.raises(ValueError, match="already connected"):
        world.pub.rizamo_connect("instagram")
    social.accounts = [dict(FB_ACC), {**FB_ACC, "id": "acc_fb2"}]
    with pytest.raises(NotEligible, match="third account"):
        world.pub.rizamo_connect("instagram")
    assert [n for n, _ in social.links] == ["instagram"], "no link that could add a paid account"


def test_reconnecting_a_lost_login_reuses_it(world, social):
    zero_cost(world.pub)
    social.accounts = [{**IG_ACC, "status": "disconnected"}, dict(TT_ACC)]
    world.pub.configure("rizamo", {"api_key": KEY})
    world.pub.rizamo_connect("instagram")
    assert social.links == [("instagram", {"connectionId": "conn_ig"})]


def test_a_paid_third_account_blocks_publishing(rz, social):
    social.accounts.append({**IG_OTHER, "billing": "awaiting_payment"})
    rz.pub.rizamo_refresh()
    st = rz.pub.overview()["rizamo"]
    assert st["free_plan"] is False and st["account_count"] == 3
    assert rz.pub.connections()["instagram"]["state"] == S.NOT_ELIGIBLE
    assert publish(rz)["queued"] is False
    assert_nothing_sent(social)


def test_disconnect_removes_the_account_in_rizamo(rz, social):
    rz.pub.rizamo_remove("acc_tt1")
    assert social.rz("/accounts/acc_tt1", "DELETE")
    assert rz.pub.overview()["rizamo"]["accounts"]["tiktok"] is None
    with pytest.raises(ValueError, match="Unknown"):
        rz.pub.rizamo_remove("acc_nope")


# ---------------------------------------------------------------- billing and status

def test_free_plan_account_is_accepted(rz, social):
    """Rizamo documents billing "active" as "covered by the plan": on the free
    plan that is one of the 2 free accounts."""
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.PUBLISHED


@pytest.mark.parametrize("billing", ["awaiting_payment", "paused", None, "trial", ""])
def test_chargeable_or_unknown_billing_is_blocked(rz, social, billing):
    acc = {**IG_ACC, "billing": billing}
    if billing is None:
        del acc["billing"]
    social.accounts = [acc, dict(TT_ACC)]
    rz.pub.rizamo_refresh()
    assert publish(rz)["queued"] is False                 # before queueing
    assert_nothing_sent(social)


@pytest.mark.parametrize("change", [
    {"billing": "awaiting_payment"}, {"billing": "paused"}, {"billing": None},
    {"status": "disconnected"}, {"status": "revoked"}, {"profileId": "prof_2"},
    {"network": "facebook"}])
def test_account_checked_again_right_before_upload(rz, social, change):
    job = publish(rz)["job"]
    social.accounts = [{**IG_ACC, **change}, dict(TT_ACC)]
    job = rz.pub.queue.step(job["id"])
    assert job["state"] == S.FAILED
    assert "nothing was sent" in job["error"].lower() or "free plan" in job["error"]
    assert_nothing_sent(social)


def test_an_expiring_login_still_publishes(rz, social):
    social.accounts = [{**IG_ACC, "status": "expiring"}, dict(TT_ACC)]
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.PUBLISHED


def test_queued_job_stops_if_a_paid_account_appears_before_upload(rz, social):
    job = publish(rz)["job"]
    social.accounts.append({**IG_OTHER, "billing": "awaiting_payment"})
    job = rz.pub.queue.step(job["id"])
    assert job["state"] == S.FAILED and "only 2 are free" in job["error"]
    assert_nothing_sent(social)


# ---------------------------------------------------------------- the approved account

def test_rizamo_needs_a_server_review(rz, social):
    result = rz.pub.publish(rz.pid, rz.clip.name, [IG], confirm=True)["results"]["instagram"]
    assert result["queued"] is False and "Review the post" in result["problems"][0]
    assert_nothing_sent(social)


def test_review_records_the_account_from_the_server(rz, social):
    forged = {**IG, "account_id": "acc_evil",
              "options": {**IG["options"], "locked_account_id": "acc_evil", "provider": "native"}}
    review = rz.pub.review(rz.pid, rz.clip.name, [forged])
    assert review["accounts"]["instagram"] == {"id": "acc_ig1", "name": "gta_clips"}
    job = publish(rz, forged, token=review["review_token"])["job"]
    assert job["options"]["locked_account_id"] == "acc_ig1"
    assert job["options"]["provider"] == "rizamo"
    assert job["account"]["id"] == "acc_ig1"


def test_account_substituted_after_review_is_rejected(rz, social):
    token = rz.pub.review(rz.pid, rz.clip.name, [IG])["review_token"]
    social.accounts = [dict(IG_OTHER), dict(TT_ACC)]
    rz.pub.rizamo_refresh()
    result = publish(rz, IG, token=token)
    assert result["queued"] is False and "account changed" in result["problems"][0]
    assert_nothing_sent(social)


def test_a_review_token_works_once(rz, social):
    token = rz.pub.review(rz.pid, rz.clip.name, [IG])["review_token"]
    assert publish(rz, IG, token=token)["queued"] is True
    with pytest.raises(ValueError, match="no longer valid"):
        publish(rz, IG, token=token)
    with pytest.raises(ValueError, match="no longer valid"):
        publish(rz, IG, token="made-up-token")


def test_an_expired_review_is_rejected(rz, social):
    token = rz.pub.review(rz.pid, rz.clip.name, [IG])["review_token"]
    rz.clock.advance(16 * 60)
    with pytest.raises(ValueError, match="expired"):
        publish(rz, IG, token=token)
    assert_nothing_sent(social)
    assert rz.pub.queue.jobs() == []


def test_a_different_clip_than_reviewed_is_rejected(rz, social):
    other = rz.clip
    second = rz.clip.parent / "002-other.mp4"
    second.write_bytes(rz.clip.read_bytes() + b"x")
    second.with_suffix(".meta.json").write_text(rz.clip.with_suffix(".meta.json").read_text())
    token = rz.pub.review(rz.pid, other.name, [IG])["review_token"]
    with pytest.raises(ValueError, match="not the one you reviewed"):
        publish(rz, IG, clip=second, token=token)
    assert rz.pub.queue.jobs() == []


def test_a_clip_file_changed_after_review_is_rejected(rz, social):
    token = rz.pub.review(rz.pid, rz.clip.name, [IG])["review_token"]
    rz.clip.write_bytes(rz.clip.read_bytes() + b"re-rendered")
    with pytest.raises(ValueError, match="file changed"):
        publish(rz, IG, token=token)
    assert rz.pub.queue.jobs() == []


@pytest.mark.parametrize("change", ["caption", "destination"])
def test_settings_changed_after_review_are_rejected(rz, social, change):
    token = rz.pub.review(rz.pid, rz.clip.name, [IG])["review_token"]
    dest = {**IG, "options": {**IG["options"], "caption": "Something else"}} \
        if change == "caption" else {"platform": "youtube", "options": {}}
    with pytest.raises(ValueError, match="changed since the review"):
        rz.pub.publish(rz.pid, rz.clip.name, [dest], confirm=True, review_token=token)
    assert rz.pub.queue.jobs() == []


def test_account_switched_before_upload_is_rejected(rz, social):
    job = publish(rz)["job"]
    social.accounts = [dict(IG_OTHER), dict(TT_ACC)]          # a different Instagram
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.FAILED and "@gta_clips" in job["error"]
    assert_nothing_sent(social)


def test_account_switched_between_upload_and_publishing_is_rejected(rz, social):
    social.media_delay = 1
    job = publish(rz)["job"]
    job = rz.pub.queue.step(job["id"])
    assert job["state"] == S.UPLOADING and social.rz("/media", "POST")
    social.accounts = [dict(IG_OTHER), dict(TT_ACC)]
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.FAILED
    assert not social.rz("/posts", "POST") and not social.rz("/publish")


def test_account_switched_after_the_draft_is_never_published(rz, social):
    def swap():
        social.accounts = [dict(IG_OTHER), dict(TT_ACC)]
    social.on_post = swap
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.FAILED and "changed since you reviewed" in job["error"] or \
        "no longer in Rizamo" in job["error"]
    assert not social.rz("/publish") and not social.published()


def test_the_approved_account_is_used_even_when_another_appears(rz, social):
    job = publish(rz)["job"]
    # A second Instagram account is added in Rizamo (listed first): the job still
    # posts only to the account you approved, never to the "current" one.
    social.accounts = [dict(IG_OTHER), dict(IG_ACC)]
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.PUBLISHED
    assert [t["accountId"] for p in social.posts.values() for t in p["targets"]] == ["acc_ig1"]
    assert not social.lookups(), "no lookup needed"


def test_a_committed_job_from_an_older_version_still_blocks_a_repost(rz, social):
    """A job saved as Failed or Cancelled after its publish request was sent
    (by an older version, or edited) still counts: the post may exist."""
    job = publish(rz)["job"]
    for state in (S.FAILED, S.CANCELLED):
        rz.pub.queue._mutate(job["id"], lambda j, st=state: j.update(
            state=st, remote={**j["remote"], "post_id": "post_9", "publish_sent": 1.0}))
        again = publish(rz)
        assert again["duplicate"] is True and again["job"]["id"] == job["id"]
    rz.pub.queue._mutate(job["id"], lambda j: j.update(
        state=S.FAILED, remote={**j["remote"], "publish_sent": None}))
    assert publish(rz)["queued"] is True, "a confirmed failure may be published again"


def test_run_time_billing_layers_together(rz, social, monkeypatch):
    """Team-wide check (cost_problem) and the approved account's own check."""
    import publishing.rizamo as rizamo
    job = publish(rz)["job"]
    social.accounts = [{**IG_ACC, "billing": "paused"}, dict(TT_ACC)]
    monkeypatch.setattr(rizamo.Rizamo, "cost_problem", lambda self: None)   # one layer off
    job = rz.pub.queue.step(job["id"])
    assert job["state"] == S.FAILED and "billing: paused" in job["error"]
    assert_nothing_sent(social)


def test_a_rizamo_tiktok_job_never_falls_back_to_the_native_app(rz, social):
    rz.pub.tiktok_native_enabled = True                   # even if it were enabled
    job = rz.pub.queue.submit("tiktok", rz.pid, rz.clip.name, rz.clip,
                              {"id": "acc_tt1"}, {**TT["options"], "provider": "rizamo"})
    rz.pub.set_routes({"tiktok": "native"})
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.FAILED and "through Rizamo" in job["error"]
    assert not [c for c in social.calls if "tiktok" in c["host"]]
    assert_nothing_sent(social)


# ---------------------------------------------------------------- limits

def test_instagram_reels_up_to_15_minutes_without_trimming(rz, social):
    clip = json.loads(rz.clip.with_suffix(".meta.json").read_text())
    for seconds, ok in ((120.0, True), (899.0, True), (901.0, False), (2.0, False)):
        clip["render"]["verified"]["duration"] = seconds
        rz.clip.with_suffix(".meta.json").write_text(json.dumps(clip))
        problems = rz.pub.preflight(rz.pid, rz.clip.name, [IG])["instagram"]
        assert (problems == []) is ok, (seconds, problems)
    assert "manual export" in problems[0] and "never trims" in problems[0]


# ---------------------------------------------------------------- publishing

def test_instagram_reel_upload_validate_publish_and_poll(rz, social):
    job = publish(rz)["job"]
    job = rz.pub.queue.step(job["id"])
    assert job["state"] != S.PUBLISHED
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.PUBLISHED
    assert job["result"]["url"] == "https://www.instagram.com/reel/post_1/"
    assert job["result"]["post_id"] == "post_1"
    body = social.last_body
    assert body["targets"] == [{"accountId": "acc_ig1", "format": "reel",
                                "options": {"instagram": {"shareToFeed": True}}}]
    assert body["text"] == "Bank heist #gta"
    assert len(social.rz("/posts/validate")) == 1 and len(social.rz("/publish")) == 1
    puts = [c for c in social.calls if c["host"] == "uploads.rizamo.example"]
    assert len(puts) == 1, "only the selected clip, once"
    keys = [c["headers"].get("Idempotency-Key") for c in social.calls
            if c["host"] == "api.rizamo.com" and c["method"] == "POST"]
    assert all(keys) and len(set(keys)) == len(keys)


def test_published_only_after_rizamo_confirms(rz, social):
    social.outcome = ["publishing", "publishing", "publishing", "published"]
    job = publish(rz)["job"]
    states = [step(rz, job["id"], 60)["state"] for _ in range(6)]
    assert states.index(S.PUBLISHED) >= 4 and S.PUBLISHED not in states[:4]


def test_multipart_upload_completes_before_posting(rz, social):
    social.multipart = True
    big = rz.clip.parent / "002-big.mp4"
    big.write_bytes(os.urandom(1024) * (PART // 1024 + 100))
    big.with_suffix(".meta.json").write_text(rz.clip.with_suffix(".meta.json").read_text())
    job = publish(rz, IG, clip=big)["job"]
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.PUBLISHED
    assert len([c for c in social.calls if c["host"] == "uploads.rizamo.example"]) == 2
    assert len(social.rz("/complete")) == 1


def test_validation_problems_stop_before_a_post_exists(rz, social):
    social.validate = {"ok": False, "problems": [{"message": "Reels need a video."}]}
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.FAILED and "Reels need a video" in job["error"]
    assert not social.rz("/posts", "POST")[1:] and not social.rz("/publish")


def assert_failed_is_final(rz, social, job):
    """A target Rizamo reports failed is never published again by Chopify:
    no Retry, and no new job for the same clip and account."""
    publishes = len(social.rz("/publish"))
    assert job["state"] == S.FAILED and job["remote"]["provider_failed"]
    assert "does not prove" in job["error"] and "manual export" in job["error"]
    with pytest.raises(ValueError, match="not retried"):
        rz.pub.retry(job["id"])
    with pytest.raises(ValueError, match="not retried"):
        rz.pub.retry(job["id"], confirm_checked=True)
    assert publish(rz)["duplicate"] is True, "a new job would be a blind repost"
    rz.pub.cancel(job["id"])
    assert publish(rz)["duplicate"] is True, "cancelling does not unlock it"
    for _ in range(5):
        rz.clock.advance(3600)
        step(rz, job["id"])
    assert len(social.rz("/publish")) == publishes, "no publish request after failed"
    assert len(social.posts) == 1 and len(social.media) == 1


def test_failed_target_is_never_published_again(rz, social):
    social.outcome = ["failed"]
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert "refused the video" in job["error"] and len(social.rz("/publish")) == 1
    assert_failed_is_final(rz, social, job)


def test_duplicate_requests_return_the_existing_job(rz, social):
    first = publish(rz)
    run_until_settled(rz.pub, first["job"]["id"])
    again = publish(rz)
    assert again["duplicate"] is True and len(social.posts) == 1


def test_lost_publish_answer_is_resolved_from_the_post(rz, social):
    social.lose.add("/v1/posts/post_1/publish")
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.PUBLISHED
    assert len(social.rz("/publish")) == 1, "the post's status showed it was publishing"


def test_server_errors_and_rate_limits_are_retried(rz, social):
    social.fail["/v1/posts"] = (503, {"error": {"code": "timeout", "message": "slow"}})
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.PUBLISHED and len(social.posts) == 1
    social.fail["/v1/accounts"] = (429, {"error": {"code": "rate_limited", "message": "x"}})
    with pytest.raises(RateLimited) as caught:
        rz.pub.rizamo_refresh()
    assert caught.value.retry_after == 7


# ---------------------------------------------------------------- unknown outcomes

def test_outage_after_publish_is_unknown_never_failed_or_reposted(rz, social):
    social.outcome = ["publishing"] * 50
    job = publish(rz)["job"]
    for _ in range(3):
        job = step(rz, job["id"])
    assert len(social.rz("/publish")) == 1
    social.down.add("/v1/posts/post_1")
    for _ in range(12):
        job = step(rz, job["id"], 4000)
    assert job["state"] == S.UNKNOWN_PUBLICATION, job
    assert job["remote"]["post_id"] == "post_1" and job["remote"]["publish_sent"]
    # publishing the same clip again returns this job instead of a new post
    again = publish(rz)
    assert again["duplicate"] is True and again["job"]["id"] == job["id"]
    with pytest.raises(ValueError):
        rz.pub.cancel(job["id"])
    assert len(social.posts) == 1 and len(social.rz("/publish")) == 1
    # Rizamo is back and the post did go out: "Check again" confirms it
    social.down.clear()
    social.posts["post_1"]["plan"] = ["published"]
    rz.pub.retry(job["id"])
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.PUBLISHED and job["result"]["post_id"] == "post_1"
    assert len(social.posts) == 1 and len(social.rz("/publish")) == 1
    assert len(social.published()) == 1


def test_check_again_while_rizamo_is_still_down_stays_unknown(rz, social):
    social.outcome = ["publishing"] * 50
    job = publish(rz)["job"]
    job = step(rz, job["id"])
    social.down.add("/v1/posts/post_1")
    for _ in range(12):
        job = step(rz, job["id"], 4000)
    rz.pub.retry(job["id"], confirm_checked=True)       # even "I checked"
    for _ in range(12):
        job = step(rz, job["id"], 4000)
    assert job["state"] == S.UNKNOWN_PUBLICATION
    assert len(social.posts) == 1 and len(social.rz("/publish")) == 1


def test_unknown_target_never_leads_to_a_new_post(rz, social):
    social.outcome = ["unknown"]
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.UNKNOWN_PUBLICATION and len(social.rz("/publish")) == 1
    assert job["remote"]["post_id"] == "post_1" and job["remote"]["media_id"] == "med_1"
    # neither "Check again" nor a confirmation that it is not on the account
    # makes a new post while Rizamo still reports it unknown
    for confirmed in (False, True, True):
        rz.pub.retry(job["id"], confirm_checked=confirmed)
        job = run_until_settled(rz.pub, job["id"])
        assert job["state"] == S.UNKNOWN_PUBLICATION
    assert len(social.posts) == 1 and len(social.media) == 1
    assert len(social.rz("/publish")) == 1, "no publish request either"
    assert publish(rz)["duplicate"] is True


def test_unknown_then_rizamo_reports_failed_is_not_published_again(rz, social):
    social.outcome = ["unknown"]
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    social.posts["post_1"]["plan"] = ["failed"]          # Rizamo later says failed
    rz.pub.retry(job["id"])                               # "Check again"
    job = run_until_settled(rz.pub, job["id"])
    assert_failed_is_final(rz, social, job)


def test_confirmed_check_still_reads_the_post_first(rz, social):
    social.outcome = ["unknown"]
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    social.posts["post_1"]["plan"] = ["published"]       # it did go out after all
    rz.pub.retry(job["id"], confirm_checked=True)
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.PUBLISHED and len(social.posts) == 1


def test_unexpected_error_after_publish_is_unknown(rz, social, monkeypatch):
    social.outcome = ["publishing"] * 5
    job = publish(rz)["job"]
    job = step(rz, job["id"])
    channel = rz.pub.adapters["instagram"].rizamo
    monkeypatch.setattr(channel, "_poll", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    job = step(rz, job["id"])
    assert job["state"] == S.UNKNOWN_PUBLICATION
    assert publish(rz)["duplicate"] is True and len(social.posts) == 1


def test_lost_post_answer_after_24_hours_finds_the_post(rz, social):
    social.lose.add("/v1/posts")
    job = publish(rz)["job"]
    job = step(rz, job["id"])
    assert len(social.posts) == 1 and not job["remote"].get("post_id")
    social.forget_keys()                                  # the kept answer is gone
    rz.clock.advance(25 * 3600)
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.PUBLISHED and len(social.posts) == 1
    assert social.lookups(), "looked the post up by its media"


def test_uncached_server_error_after_the_post_was_made_finds_it(rz, social):
    social.fail_after["/v1/posts"] = 503                  # done, but 5xx (never kept)
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.PUBLISHED and len(social.posts) == 1
    assert len(social.published()) == 1


# ---------------------------------------------------------------- media recovery

def test_interrupted_upload_resumes_into_the_same_media(rz, social):
    social.put_status = [503]
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.PUBLISHED
    assert len(social.media) == 1, "the retried POST /media replayed (Idempotency-Key)"


def test_failed_processing_recovers_with_a_new_upload(rz, social):
    social.fail_media = 1
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.PUBLISHED
    assert len(social.media) == 2 and len(social.posts) == 1
    assert social.last_body["mediaIds"] == ["med_2"]
    keys = [c["headers"]["Idempotency-Key"] for c in social.rz("/media", "POST")]
    assert keys == [f"chopify-{job['id']}-media-1", f"chopify-{job['id']}-media-2"]


@pytest.mark.parametrize("status", [403, 404, 410])
def test_expired_upload_link_recovers_with_a_new_upload(rz, social, status):
    social.put_status = [status]
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.PUBLISHED
    assert len(social.media) == 2 and len(social.posts) == 1


@pytest.mark.parametrize("status", [400, 401, 411, 413, 415, 422])
def test_errors_a_new_upload_cannot_fix_stop_at_once(rz, social, status):
    social.put_status = [status] * 5
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.FAILED and "Nothing was posted" in job["error"]
    assert len(social.media) == 1, "the same file is not uploaded again"
    assert len([c for c in social.calls if c["host"] == "uploads.rizamo.example"]) == 1
    assert not social.posts


@pytest.mark.parametrize("status", [408, 429, 500, 503])
def test_timeouts_and_rate_limits_repeat_the_same_upload(rz, social, status):
    social.put_status = [status]
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.PUBLISHED
    assert len(social.media) == 1 and len(social.posts) == 1


def test_media_recovery_stops_after_three_uploads(rz, social):
    social.put_status = [403, 403, 403]
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.FAILED and "manual export" in job["error"]
    assert len(social.media) == 3 and not social.posts
    rz.pub.retry(job["id"])
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.FAILED and len(social.media) == 3, "no fourth upload"
    assert publish(rz)["queued"] is True, "nothing was posted: queuing again is allowed"


def test_failed_processing_twice_stops(rz, social):
    social.fail_media = 5
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.FAILED and "twice" in job["error"]
    assert len(social.media) == 2 and not social.posts


# ---------------------------------------------------------------- secrets

def test_the_api_key_never_leaks(rz, social):
    social.fail["/v1/posts/validate"] = (400, {"error": {
        "code": "invalid_request", "message": f"bad request with key {KEY}"}})
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.FAILED and KEY not in job["error"]
    assert "[redacted]" in job["error"]
    overview = json.dumps(rz.pub.overview())
    jobs = (rz.tmp / "config" / "publishing" / "jobs.json").read_text()
    logs = Path(os.environ["CHOPIFY_LOG_DIR"])
    written = "".join(p.read_text(errors="ignore") for p in logs.rglob("*") if p.is_file())
    for text in (overview, jobs, written):
        assert KEY not in text and "sig=S1" not in text
    import sys
    if sys.platform == "win32":
        raw = (rz.tmp / "config" / "publishing" / "rizamo.app.bin").read_bytes()
        assert raw.startswith(b"DPAPI1") and KEY.encode() not in raw


# ---------------------------------------------------------------- Studio

@pytest.fixture
def studio(tmp_path, social, monkeypatch):
    monkeypatch.setattr(transport, "default", social)
    httpd = dashboard.make_server(tmp_path / "projects", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    httpd.base = f"http://127.0.0.1:{httpd.server_port}"
    yield httpd
    httpd.shutdown()
    httpd.server_close()
    httpd.app.close()


def test_studio_rizamo_settings_routes(studio, social):
    social.accounts = [dict(FB_ACC)]
    status, data = call(studio, "/api/publishing/rizamo/configure", {"values": {"api_key": KEY}})
    assert status == 200 and KEY not in json.dumps(data)
    status, data = call(studio, "/api/publishing/rizamo/connect", {"network": "instagram"})
    assert status == 200 and data["url"].startswith("https://app.rizamo.com/")
    status, data = call(studio, "/api/publishing/rizamo/connect", {"network": "tiktok"})
    assert status == 400 and "manual export" in data["error"]
    social.accounts.append({**FB_ACC, "id": "acc_fb2"})
    status, data = call(studio, "/api/publishing/rizamo/refresh", {})
    assert status == 200 and data["account_count"] == 2
    status, data = call(studio, "/api/publishing/rizamo/connect", {"network": "instagram"})
    assert status == 400 and "third account" in data["error"]
    status, overview = call(studio, "/api/publishing")
    assert overview["routes"]["x"] == "manual" and overview["routes"]["tiktok"] == "manual"
    assert overview["route_rules"] == {"tiktok_native": False}
    assert KEY not in json.dumps(overview)
    status, data = call(studio, "/api/publishing/routing/configure", {"values": {"x": "native"}})
    assert status == 400 and "zero-cost" in data["error"]
    status, data = call(studio, "/api/publishing/routing/configure",
                        {"values": {"tiktok": "rizamo"}})
    assert status == 400 and "manual export" in data["error"]


# ---------------------------------------------------------------- publish recovery
# https://docs.rizamo.com/api/posts/publish: "Every target that is not live goes
# out now, failed ones included. ... Targets whose result is unknown are left
# alone: check the network first." Chopify sends publish for a post once, and
# again only after Rizamo reports that post's target "failed".

PLANS = {"publishing": ["publishing", "publishing", "published"],
         "published": ["published"], "failed": ["failed"], "unknown": ["unknown"]}
EXPECT = {"publishing": S.PUBLISHED, "published": S.PUBLISHED, "failed": S.FAILED,
          "unknown": S.UNKNOWN_PUBLICATION}


@pytest.mark.parametrize("state", ["publishing", "published", "failed", "unknown"])
def test_lost_publish_answer_then_each_target_state(rz, social, state):
    social.lose.add("/v1/posts/post_1/publish")          # it ran; the answer is lost
    social.outcome = PLANS[state]
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == EXPECT[state]
    assert len(social.rz("/publish")) == 1, "never sent again for an uncertain answer"
    assert len(social.posts) == 1 and len(social.published()) <= 1


def test_pending_target_after_publish_is_never_resent(rz, social):
    social.fail["/v1/posts/post_1/publish"] = (503, {"error": {"code": "timeout",
                                                               "message": "slow"}})
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"], steps=40)
    assert social.posts["post_1"]["status"] == "draft"      # still pending in Rizamo
    assert job["state"] == S.UNKNOWN_PUBLICATION and "draft" in job["error"]
    assert len(social.rz("/publish")) == 1


@pytest.mark.parametrize("status, code", [(409, "idempotency_key_in_use"), (409, "conflict"),
                                          (429, "rate_limited"), (500, "internal")])
def test_409_429_and_5xx_on_publish_are_uncertain(rz, social, status, code):
    social.fail["/v1/posts/post_1/publish"] = (status, {"error": {"code": code,
                                                                  "message": "no"}})
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"], steps=40)
    assert job["state"] == S.UNKNOWN_PUBLICATION
    assert job["remote"]["publish_sent"] and job["remote"]["post_id"] == "post_1"
    assert publish(rz)["duplicate"] is True
    # "Check again" while Rizamo still shows the draft sends nothing
    rz.pub.retry(job["id"])
    job = run_until_settled(rz.pub, job["id"], steps=40)
    assert job["state"] == S.UNKNOWN_PUBLICATION and len(social.rz("/publish")) == 1
    # you publish the draft from Rizamo's web app; "Check again" confirms it
    post = social.posts["post_1"]
    post["status"], post["plan"] = "scheduled", ["published"]
    for t in post["targets"]:
        t["status"] = "publishing"
    rz.pub.retry(job["id"])
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.PUBLISHED and job["result"]["post_id"] == "post_1"
    assert len(social.rz("/publish")) == 1 and len(social.posts) == 1


@pytest.mark.parametrize("lost", [False, True])
def test_failed_after_a_lost_publish_answer_is_not_published_again(rz, social, lost):
    if lost:
        social.lose.add("/v1/posts/post_1/publish")
    social.outcome = ["publishing", "failed"]
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert_failed_is_final(rz, social, job)


def test_a_refused_publish_uses_a_new_key_when_you_retry(rz, social):
    social.fail["/v1/posts/post_1/publish"] = (400, {"error": {"code": "invalid_request",
                                                               "message": "bad"}})
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.FAILED and len(social.rz("/publish")) == 1
    rz.pub.retry(job["id"])
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.PUBLISHED and len(social.posts) == 1
    keys = [c["headers"]["Idempotency-Key"] for c in social.rz("/publish")]
    assert len(keys) == 2 and keys[0] != keys[1], "a kept refusal would be replayed"


def test_repeated_checks_while_rizamo_is_down_send_nothing(rz, social):
    social.outcome = ["unknown"]
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    posts_before = len([c for c in social.calls if c["method"] == "POST"])
    social.down.update({"/v1/posts/post_1", "/v1/accounts", "/v1/profiles"})
    for _ in range(3):
        rz.pub.retry(job["id"])
        for _ in range(10):
            job = step(rz, job["id"], 4000)
        assert job["state"] == S.UNKNOWN_PUBLICATION
    assert len([c for c in social.calls if c["method"] == "POST"]) == posts_before


# ---------------------------------------------------------------- lost create answers
# https://docs.rizamo.com/errors (Retries): "If the answer is lost, send the same
# request again with the same key: for 24 hours it gets the first answer ... A
# post is not created a second time." GET /posts has no documented consistency.

def test_lost_create_answer_within_24_hours_replays_the_first_answer(rz, social):
    social.lose.add("/v1/posts")
    social.hidden_lookups = 99                            # the list never shows it
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.PUBLISHED and len(social.posts) == 1
    creates = [c for c in social.calls if c["path"] == "/v1/posts" and c["method"] == "POST"]
    assert len(creates) == 2
    assert creates[0]["headers"]["Idempotency-Key"] == creates[1]["headers"]["Idempotency-Key"]


def test_lost_create_answer_after_24_hours_is_left_to_you(rz, social):
    social.lose.add("/v1/posts")
    social.hidden_lookups = 99                            # delayed visibility
    job = publish(rz)["job"]
    job = step(rz, job["id"])
    assert len(social.posts) == 1 and not job["remote"].get("post_id")
    social.forget_keys()
    rz.clock.advance(25 * 3600)
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.NEEDS_ATTENTION and "over 24 hours" in job["error"]
    creates = [c for c in social.calls if c["path"] == "/v1/posts" and c["method"] == "POST"]
    assert len(creates) == 1 and len(social.posts) == 1, "no second draft from empty lookups"
    assert not social.rz("/publish")
    rz.pub.retry(job["id"], confirm_checked=True)         # checking again changes nothing
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.NEEDS_ATTENTION and len(social.posts) == 1
    rz.pub.cancel(job["id"])                              # you reconcile it in Rizamo


def test_delayed_visibility_then_the_post_appears(rz, social):
    social.lose.add("/v1/posts")
    social.hidden_lookups = 1
    job = publish(rz)["job"]
    job = step(rz, job["id"])
    social.forget_keys()
    rz.clock.advance(25 * 3600)
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.NEEDS_ATTENTION              # the first lookup missed it
    rz.pub.retry(job["id"], confirm_checked=True)         # it shows now
    job = run_until_settled(rz.pub, job["id"])
    assert job["state"] == S.PUBLISHED and len(social.posts) == 1


def test_remaining_risk_is_an_extra_draft_never_a_second_reel(rz, social):
    """Documented gap: a 5xx is not kept ("almost always changed nothing"), so
    if the post was made anyway and the list lags, the same-key resend runs
    again and a second draft exists. Drafts never go out; only the post whose
    ID the job holds is published."""
    social.fail_after["/v1/posts"] = 503
    social.hidden_lookups = 1
    job = run_until_settled(rz.pub, publish(rz)["job"]["id"])
    assert job["state"] == S.PUBLISHED
    assert len(social.posts) == 2 and len(social.published()) == 1
    assert social.posts["post_1"]["status"] == "draft"
    assert job["result"]["post_id"] == "post_2"
