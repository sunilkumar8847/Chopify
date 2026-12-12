"""Phase 7: consent-based automatic publishing (YouTube API mocked)."""
import json
from pathlib import Path

import pytest

import publish_consent
from publish_consent import AutoPublisher, ConsentError, ConsentStore
from test_youtube import API, Clock, FakeGoogle, make_clip, queue_for, sign_in  # noqa: F401
from youtube_auth import YouTubeAccount
import youtube_data
from youtube_upload import StoreBusy, UploadError


class Google(FakeGoogle):
    """Adds videoCategories.list and videos.list (status) to the fake API."""

    assignable = True
    deleted = set()

    def __call__(self, method, url, headers=None, body=None, timeout=60):
        if url.startswith(f"{API}/videoCategories"):
            self.calls.append((method, url))
            # Like the real API: exactly one of id / regionCode / hl.
            filters = [f for f in ("id=", "regionCode=", "hl=") if f"&{f}" in url or f"?{f}" in url]
            if "id=" in url and "regionCode=" in url:
                return 400, {}, json.dumps({"error": {"code": 400, "message": (
                    "Incompatible parameters specified in the request: id, regionCode"),
                    "errors": [{"reason": "incompatibleParameters"}]}}).encode()
            assert len(filters) == 1, url
            return 200, {}, json.dumps({"items": [
                {"id": "1", "snippet": {"title": "Film & Animation", "assignable": True}},
                {"id": "20", "snippet": {"title": "Gaming", "assignable": self.assignable}},
                {"id": "22", "snippet": {"title": "People & Blogs", "assignable": True}}]}).encode()
        if url.startswith(f"{API}/videos?"):
            self.calls.append((method, url))
            ids = url.split("id=")[1].split("&")[0].split("%2C")
            return 200, {}, json.dumps({"items": [
                {"id": i, "status": {"uploadStatus": "processed"}} for i in ids
                if i not in self.deleted]}).encode()
        return super().__call__(method, url, headers, body, timeout)


@pytest.fixture
def setup(tmp_path):
    from test_youtube import CLIENT
    clock = Clock()
    google = Google(clock)
    client = tmp_path / "client_secret_test.json"
    client.write_text(json.dumps(CLIENT))
    account = YouTubeAccount(tmp_path / "config", http=google, clock=clock)
    account.import_client(client)
    sign_in(account, google)
    queue = queue_for(account, clock)
    store = ConsentStore(tmp_path / "config", clock=clock)
    channel = lambda: account.status()["channel"]  # noqa: E731
    publisher = AutoPublisher(store, queue, channel, clock=clock)
    data = youtube_data.DataClient(account)
    return {"clock": clock, "google": google, "account": account, "queue": queue,
            "store": store, "publisher": publisher, "data": data, "tmp": tmp_path,
            "channel": channel()}


def choices(channel, **changes):
    base = {"channel_id": channel["id"], "visibility": "unlisted", "made_for_kids": False,
            "region_code": "IN", "game": "GTA 6", "title_template": "{hook} | {game}",
            "description_template": "From {stream} on {date}. #{game}", "daily_limit": 2,
            "min_score": 7, "confirm": True}
    return {**base, **changes}


def check(setup):
    return lambda cid, region: publish_consent.check_category(setup["data"], cid, region)


@pytest.mark.parametrize("change, message", [
    ({"visibility": None}, "no default"),
    ({"visibility": "public"}, "PUBLIC"),
    ({"made_for_kids": None}, "made for kids"),
    ({"made_for_kids": "no"}, "made for kids"),
    ({"confirm": False}, "consent box"),
    ({"channel_id": "UC-other"}, "connected channel"),
    ({"daily_limit": 0}, "Daily limit"),
    ({"region_code": "India"}, "region"),
    ({"title_template": "{hook} {secret}"}, "Unknown placeholders"),
])
def test_every_choice_must_be_explicit(setup, change, message):
    with pytest.raises(ConsentError, match=message):
        setup["store"].create("proj1", choices(setup["channel"], **change), setup["channel"],
                              check(setup))
    assert setup["store"].active_for("proj1") is None


def test_gaming_category_is_checked_for_the_region(setup):
    setup["google"].assignable = False
    with pytest.raises(ConsentError, match="cannot be assigned"):
        setup["store"].create("proj1", choices(setup["channel"]), setup["channel"],
                              check(setup))
    setup["google"].assignable = True
    consent = setup["store"].create("proj1", choices(setup["channel"]), setup["channel"],
                                    check(setup))
    assert consent["category_check"]["title"] == "Gaming" and consent["region_code"] == "IN"
    assert any("videoCategories" in url and "regionCode=IN" in url and "id=" not in url
               for _, url in setup["google"].calls), "one filter only (no id + regionCode)"


def test_unknown_category_in_a_region_is_explained(setup):
    with pytest.raises(ConsentError, match="does not exist in region IN"):
        publish_consent.check_category(setup["data"], "99", "IN")


def test_consented_clips_upload_with_the_chosen_settings_and_are_verified(setup):
    setup["store"].create("proj1", choices(setup["channel"]), setup["channel"], check(setup))
    clip = make_clip(setup["tmp"], "001-live.mp4")
    entry, reason = setup["publisher"].offer("proj1", clip, {"hook": "that clutch", "stream":
                                                             "Night stream", "date": "22 Nov"},
                                             score=8.5)
    assert reason == "queued" and entry["state"] == "queued" and entry["consent_id"]
    assert entry["metadata"]["title"] == "that clutch | GTA 6"
    setup["queue"].process()
    sent = setup["google"].inserts[0]
    assert sent["status"]["privacyStatus"] == "unlisted", "the user's choice, never public"
    assert sent["status"]["selfDeclaredMadeForKids"] is False
    assert sent["snippet"]["categoryId"] == "20"
    done = setup["queue"].get(entry["id"])
    assert done["state"] == "uploaded"
    assert setup["queue"].verify_uploaded([done["id"]]) == {done["id"]: "processed"}
    # The same clip is never uploaded twice.
    again, why = setup["publisher"].offer("proj1", clip, {"hook": "x"}, score=9)
    assert why == "already queued or uploaded" and len(setup["google"].inserts) == 1


def test_low_scores_daily_limit_and_other_channels_are_respected(setup):
    setup["store"].create("proj1", choices(setup["channel"], daily_limit=1), setup["channel"],
                          check(setup))
    low, why = setup["publisher"].offer("proj1", make_clip(setup["tmp"], "a.mp4", 40_001), {},
                                        score=5.0)
    assert low is None and "below" in why
    first, _ = setup["publisher"].offer("proj1", make_clip(setup["tmp"], "b.mp4", 40_002), {},
                                        score=9.0)
    second, why = setup["publisher"].offer("proj1", make_clip(setup["tmp"], "c.mp4", 40_003),
                                           {}, score=9.0)
    assert first and second is None and "daily limit" in why
    none, why = setup["publisher"].offer("other-project", make_clip(setup["tmp"], "d.mp4",
                                                                    40_004), {}, score=9.0)
    assert none is None and why == "no consent"
    setup["publisher"].channel = lambda: {"id": "UC-someone-else"}
    setup["clock"].now += 86400
    moved, why = setup["publisher"].offer("proj1", make_clip(setup["tmp"], "e.mp4", 40_005),
                                          {}, score=9.0)
    assert moved is None and "consented channel" in why


def test_public_needs_the_typed_confirmation(setup):
    consent = setup["store"].create("proj1", choices(setup["channel"], visibility="public",
                                                     public_confirmed=True),
                                    setup["channel"], check(setup))
    assert consent["visibility"] == "public" and consent["public_confirmed"]
    entry, _ = setup["publisher"].offer("proj1", make_clip(setup["tmp"]), {}, score=9)
    assert entry["metadata"]["privacy"] == "public"


def test_revoking_withdraws_queued_uploads_and_keeps_history(setup):
    setup["store"].create("proj1", choices(setup["channel"], daily_limit=3), setup["channel"],
                          check(setup))
    done, _ = setup["publisher"].offer("proj1", make_clip(setup["tmp"], "a.mp4", 40_010), {},
                                       score=9)
    setup["queue"].process()
    waiting, _ = setup["publisher"].offer("proj1", make_clip(setup["tmp"], "b.mp4", 40_011), {},
                                          score=9)
    result = setup["publisher"].revoke("proj1")
    assert result["withdrawn"] == 1
    assert setup["queue"].get(waiting["id"])["state"] == "draft"
    assert setup["queue"].get(done["id"])["state"] == "uploaded", "history kept"
    assert setup["store"].active_for("proj1") is None
    none, why = setup["publisher"].offer("proj1", make_clip(setup["tmp"], "c.mp4", 40_012), {},
                                         score=9)
    assert none is None and why == "no consent"
    assert setup["store"].all()[0]["revoked_reason"] == "user"


# ============================================================ turning auto-publish off

def consented(setup, *names, size=40_000, **changes):
    """Auto-publish on, and these clips queued by it."""
    setup["store"].create("proj1", choices(setup["channel"], daily_limit=10, **changes),
                          setup["channel"], check(setup))
    out = []
    for n, name in enumerate(names):
        entry, why = setup["publisher"].offer(
            "proj1", make_clip(setup["tmp"], name, size + n), {"hook": f"Clip {n}"}, score=9)
        assert why == "queued"
        out.append(entry)
    return out


def network(setup, handler):
    """``handler(method, url, headers, send)`` sits before the fake YouTube."""
    account, real = setup["account"], setup["account"].http

    def http(method, url, headers=None, body=None, timeout=60):
        return handler(method, url, headers or {},
                       lambda: real(method, url, headers, body, timeout))
    account.http = http
    return lambda: setattr(account, "http", real)


def fail_puts(method, url, headers, send):
    if method == "PUT":
        raise ConnectionResetError("offline")
    return send()


def later(setup, hours=48):
    """Every wake-up the queue asks for."""
    queue, clock = setup["queue"], setup["clock"]
    for _ in range(10):
        queue.process()
        wake = queue.next_wakeup()
        if wake is None or wake > clock.now + hours * 3600:
            return
        clock.now = max(clock.now, wake)


def assert_withdrawn(setup, entry):
    now = setup["queue"].get(entry["id"])
    assert now["state"] == "draft" and now["approved_at"] is None and not now["next_attempt"]
    assert "Approve this clip" in now["error"]
    assert Path(now["file"]).is_file() and now["metadata"] == entry["metadata"], "kept"
    return now


def test_turning_off_while_queued_stops_every_waiting_clip(setup):
    entries = consented(setup, "a.mp4", "b.mp4", "c.mp4")
    result = setup["publisher"].revoke("proj1")
    assert (result["withdrawn"], result["checking"]) == (3, 0)
    later(setup)
    for entry in entries:
        assert_withdrawn(setup, entry)
    assert setup["google"].inserts == []
    with pytest.raises(UploadError):
        setup["queue"].retry(entries[0]["id"])            # Retry is not an approval
    setup["queue"].approve(entries[0]["id"], confirm=True)
    later(setup)
    assert len(setup["google"].videos) == 1, "your own approval uploads it"


def test_turning_off_during_retry_backoff_sends_nothing_more(setup):
    [entry] = consented(setup, "a.mp4")                   # several parts, none arrives
    online = network(setup, fail_puts)
    setup["queue"].process()
    online()
    waiting = setup["queue"].get(entry["id"])
    assert waiting["state"] == "failed" and waiting["next_attempt"]
    assert setup["publisher"].revoke("proj1")["withdrawn"] == 1
    later(setup)
    assert_withdrawn(setup, entry)
    assert setup["google"].videos == {}


def test_turning_off_while_the_daily_limit_waits(setup):
    setup["queue"].update_settings({"max_uploads_per_day": 1})
    entries = consented(setup, "a.mp4", "b.mp4", "c.mp4")
    setup["queue"].process()
    assert setup["publisher"].revoke("proj1")["withdrawn"] == 2
    later(setup)
    assert [setup["queue"].get(e["id"])["state"] for e in entries] == ["uploaded", "draft", "draft"]


@pytest.mark.parametrize("breaks", [False, True])
def test_turning_off_during_an_upload(setup, breaks):
    """The attempt that is running finishes. When it fails it is not repeated."""
    first, second = consented(setup, "a.mp4", "b.mp4")
    off = []

    def handler(method, url, headers, send):
        if method == "PUT" and not off:
            off.append(setup["publisher"].revoke("proj1"))
            assert (off[0]["withdrawn"], off[0]["checking"]) == (1, 1)
            if breaks:
                raise ConnectionResetError("offline")
        return send()
    network(setup, handler)
    later(setup)
    assert_withdrawn(setup, second)
    if breaks:
        assert_withdrawn(setup, first)
        assert setup["google"].videos == {}
    else:
        assert setup["queue"].get(first["id"])["state"] == "uploaded"
        assert len(setup["google"].videos) == 1


def last_part_unanswered(setup, arrives):
    """The only part of the clip was sent and its answer lost."""
    lost = []

    def handler(method, url, headers, send):
        if lost:
            raise ConnectionResetError("offline")
        if method == "PUT":
            if arrives:
                send()
            lost.append(1)
            raise ConnectionResetError("answer lost")
        return send()
    online = network(setup, handler)
    setup["queue"].process()
    online()


def test_turning_off_keeps_a_video_youtube_already_has(setup):
    [entry] = consented(setup, "a.mp4", size=9_000)
    last_part_unanswered(setup, arrives=True)
    result = setup["publisher"].revoke("proj1")
    assert (result["withdrawn"], result["checking"]) == (0, 1)
    later(setup)
    done = setup["queue"].get(entry["id"])
    assert done["state"] == "uploaded" and done["video_id"] == "vid-1"
    assert len(setup["google"].inserts) == 1


def test_turning_off_withdraws_once_youtube_says_it_has_nothing(setup):
    [entry] = consented(setup, "a.mp4", size=9_000)
    last_part_unanswered(setup, arrives=False)
    setup["publisher"].revoke("proj1")
    later(setup)
    assert_withdrawn(setup, entry)
    assert setup["google"].videos == {} and len(setup["google"].inserts) == 1


def test_turning_off_with_an_unknown_outcome_waits_for_you(setup):
    [entry] = consented(setup, "a.mp4", size=9_000)
    last_part_unanswered(setup, arrives=False)
    setup["google"].expire_sessions = True
    setup["publisher"].revoke("proj1")
    later(setup)
    for _ in range(2):                                    # also after "Check again"
        stuck = setup["queue"].get(entry["id"])
        assert stuck["state"] == "needs_attention" and "Auto-publish is off" in stuck["error"]
        assert len(setup["google"].inserts) == 1
        setup["queue"].retry(entry["id"])
        later(setup)
    setup["google"].expire_sessions = False
    setup["queue"].retry(entry["id"], confirm_absent=True)      # "It is not there: upload again"
    later(setup)
    assert setup["queue"].get(entry["id"])["state"] == "uploaded"
    assert len(setup["google"].videos) == 1


@pytest.mark.parametrize("on_again", [False, True])
def test_the_worker_itself_refuses_clips_without_consent(setup, monkeypatch, on_again):
    entries = consented(setup, "a.mp4", "b.mp4")
    with monkeypatch.context() as patch:                  # the queue file is in use
        patch.setattr(setup["queue"], "entries", lambda: (_ for _ in ()).throw(StoreBusy("busy")))
        assert setup["publisher"].revoke("proj1")["withdrawn"] == 0
    assert setup["queue"].get(entries[0]["id"])["state"] == "queued"
    if on_again:                                          # a new consent, for new clips
        setup["store"].create("proj1", choices(setup["channel"]), setup["channel"], check(setup))
    later(setup)
    for entry in entries:
        assert_withdrawn(setup, entry)
    assert setup["google"].inserts == []


def test_turning_off_covers_replaced_consents_but_not_your_own_approval(setup):
    old, mine = consented(setup, "a.mp4", "b.mp4")
    setup["queue"].update_metadata(mine["id"], {**mine["metadata"], "title": "Mine"})
    setup["queue"].approve(mine["id"], confirm=True)
    setup["store"].create("proj1", choices(setup["channel"]), setup["channel"], check(setup))
    assert setup["publisher"].revoke("proj1")["withdrawn"] == 1
    later(setup)
    assert_withdrawn(setup, old)
    assert setup["queue"].get(mine["id"])["state"] == "uploaded"


def test_an_unreadable_consent_file_is_neither_erased_nor_taken_as_no(setup, monkeypatch):
    [entry] = consented(setup, "a.mp4")
    path = setup["store"].path
    good = path.read_text(encoding="utf-8")
    path.write_text('[{"id": "cut off', encoding="utf-8")
    for action in (lambda: setup["publisher"].revoke("proj1"),
                   lambda: setup["store"].active_for("proj1")):
        with pytest.raises(ConsentError, match="could not be read"):
            action()
    setup["queue"].process()
    assert setup["google"].inserts == [], "not sent while the consent is unknown"
    assert path.read_text(encoding="utf-8") == '[{"id": "cut off'
    path.write_text(good, encoding="utf-8")
    later(setup)
    assert setup["queue"].get(entry["id"])["state"] == "uploaded"
