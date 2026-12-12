"""The YouTube queue never strands a clip (fake YouTube only)."""
import ctypes
import http.client
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

import youtube_upload
from publishing import status as S
from test_publishing import DESTS, world  # noqa: F401 - fixture
from test_youtube import (account, approved, clock, connected, google,  # noqa: F401
                          make_clip, queue_for)

REPO = Path(__file__).resolve().parents[1]


def wait_for(check, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def studio(tmp_path, connected, google, monkeypatch):
    """Studio's real upload lane on the fake YouTube, in real time."""
    import dashboard
    httpd = dashboard.make_server(tmp_path / "projects", port=0)
    app = httpd.app
    connected.clock = google.clock = time.time
    connected.access_token(force_refresh=True)
    app.youtube, app.uploads = connected, queue_for(connected, time.time)
    app.uploads.update_settings({"max_uploads_per_day": 50})
    app.publisher.adapters["youtube"].account = connected
    app.publisher.adapters["youtube"].uploads = app.uploads
    yield app
    httpd.server_close()
    app.close()


def hold_first_upload(google, account):
    """Uploads block until ``release`` is set; ``started`` tells one is running."""
    started, release = threading.Event(), threading.Event()
    real = account.http

    def slow(method, url, headers=None, body=None, timeout=60):
        if method == "PUT" and not release.is_set():
            started.set()
            release.wait(20)
        return real(method, url, headers, body, timeout)
    account.http = slow
    return started, release


def states(queue):
    return [e["state"] for e in queue.entries()]


def test_clips_approved_while_another_uploads_are_uploaded_too(studio, google, tmp_path):
    # 3 December 2026: one of four clips uploaded, three waited 24.8 h.
    started, release = hold_first_upload(google, studio.youtube)
    approved(studio.uploads, tmp_path, "1.mp4", 1001)
    studio.kick_uploads()
    assert started.wait(10)
    for n in (2, 3, 4):
        approved(studio.uploads, tmp_path, f"{n}.mp4", 1000 + n)
        studio.kick_uploads()
    release.set()
    assert wait_for(lambda: states(studio.uploads) == ["uploaded"] * 4), states(studio.uploads)
    assert len(google.inserts) == 4


def test_one_unexpected_error_does_not_stop_the_other_clips(connected, google, clock, tmp_path):
    queue = queue_for(connected, clock)
    entries = [approved(queue, tmp_path, f"{n}.mp4", 1000 + n) for n in (1, 2, 3)]
    real = connected.http

    def broken(method, url, headers=None, body=None, timeout=60):
        if method == "PUT" and url.endswith("/1"):
            raise http.client.IncompleteRead(b"")
        return real(method, url, headers, body, timeout)
    connected.http = broken
    queue.process()
    assert states(queue)[1:] == ["uploaded", "uploaded"]
    assert states(queue)[0] != "uploading", "nothing is working on it"
    connected.http = real
    queue.retry(entries[0]["id"])
    queue.process()
    assert states(queue) == ["uploaded"] * 3 and len(google.inserts) == 3


def publish_clips(app, count):
    """``count`` clips sent from Share & Export, as the Publish button does."""
    from test_publishing import clip_in
    jobs = []
    for n in range(1, count + 1):
        pid, clip = clip_in(app.root, f"{n:03d}-clip.mp4", seconds=20, size=2000 + n, seed=n)
        result = app.publisher.publish(pid, clip.name, [DESTS["youtube"]], confirm=True)
        jobs.append(result["results"]["youtube"]["job"]["id"])
    return jobs


@pytest.mark.parametrize("count", [1, 3, 5, 10])
def test_every_clip_published_together_uploads(studio, google, count):
    # The "Upload & export history" path: publishing/jobs.json, then uploads.json.
    started, release = hold_first_upload(google, studio.youtube)
    jobs = publish_clips(studio, count)
    assert started.wait(20)
    assert wait_for(lambda: len(studio.uploads.entries()) == count)
    release.set()
    assert wait_for(lambda: states(studio.uploads) == ["uploaded"] * count, 60), \
        (states(studio.uploads), [studio.publisher.queue.get(j)["label"] for j in jobs])
    assert len(google.inserts) == count


def test_retry_in_the_history_restarts_the_upload(studio, google):
    google.insert_error = (400, "invalidTitle")
    [job] = publish_clips(studio, 1)
    assert wait_for(lambda: studio.publisher.queue.get(job)["state"] == S.FAILED)
    google.insert_error = None
    studio.publisher.retry(job)
    assert wait_for(lambda: states(studio.uploads) == ["uploaded"]), states(studio.uploads)
    assert len(google.inserts) == 1 and len(studio.publisher.queue.jobs()) == 1


# ================================================= one upload, every kind of trouble

@pytest.fixture
def queue(connected, clock):
    return queue_for(connected, clock)


def intercept(account, handler):
    """``handler(method, url, headers, body, send)`` sits before the fake YouTube."""
    real = account.http

    def http_(method, url, headers=None, body=None, timeout=60):
        def send():
            return real(method, url, headers, body, timeout)
        return handler(method, url, headers or {}, body, send)
    account.http = http_
    return lambda: setattr(account, "http", real)


def is_chunk(method, headers):
    return method == "PUT" and not headers["Content-Range"].startswith("bytes */")


def is_final(method, headers):
    if not is_chunk(method, headers):
        return False
    sent, size = headers["Content-Range"].removeprefix("bytes ").split("/")
    return int(sent.split("-")[1]) == int(size) - 1


def file_bytes(entry):
    with open(entry["file"], "rb") as handle:
        return handle.read()


def session_data(google):
    return [s["data"] for s in google.sessions.values()]


def lose_final_answer(queue, google):
    """YouTube accepts the video but every answer after that is lost."""
    lost = {"on": False}

    def handler(method, url, headers, body, send):
        if lost["on"]:
            raise ConnectionResetError("offline")
        if is_final(method, headers):
            send()
            lost["on"] = True
            raise ConnectionResetError("answer lost")
        return send()
    return intercept(queue.account, handler)


def test_one_pass_also_takes_clips_approved_meanwhile(queue, google, tmp_path):
    approved(queue, tmp_path, "a.mp4", 1001)

    def handler(method, url, headers, body, send):
        if is_chunk(method, headers) and len(queue.entries()) == 1:
            approved(queue, tmp_path, "b.mp4", 1002)
        return send()
    intercept(queue.account, handler)
    queue.process()
    assert states(queue) == ["uploaded"] * 2


def test_clip_approved_as_the_lane_finishes_is_not_forgotten(studio, tmp_path, monkeypatch):
    def last_moment(delay):             # the lane is still busy but looks no more
        if len(studio.uploads.entries()) == 1:
            approved(studio.uploads, tmp_path, "b.mp4", 1002)
            studio.kick_uploads()
    monkeypatch.setattr(studio, "_schedule_storage", last_moment)
    approved(studio.uploads, tmp_path, "a.mp4", 1001)
    studio.kick_uploads()
    assert wait_for(lambda: states(studio.uploads) == ["uploaded"] * 2)


def test_network_failure_halfway_resumes_where_youtube_stopped(queue, google, tmp_path):
    entry = approved(queue, tmp_path, size=60_000)
    drops = iter([False, True, False, True])

    def handler(method, url, headers, body, send):
        if is_chunk(method, headers) and next(drops, False):
            raise ConnectionResetError("dropped")
        return send()
    intercept(queue.account, handler)
    queue.process()
    done = queue.get(entry["id"])
    assert done["state"] == "uploaded" and done["bytes_sent"] == 60_000
    assert len(google.inserts) == 1 and session_data(google) == [file_bytes(entry)]


def test_progress_and_session_are_saved_for_the_right_clip(queue, google, tmp_path):
    entry = approved(queue, tmp_path, size=60_000)
    other = approved(queue, tmp_path, "b.mp4", 999)
    seen = []

    def handler(method, url, headers, body, send):
        if is_chunk(method, headers):
            seen.append((queue.get(entry["id"]), queue.get(other["id"])))
        return send()
    intercept(queue.account, handler)
    queue.process()
    during, waiting = seen[2]
    assert during["bytes_sent"] == 2 * 16_384 and during["session"] and during["last_progress_at"]
    assert youtube_upload.stage(during, queue.clock()) == ("uploading", "Uploading")
    assert waiting["session"] is None and youtube_upload.stage(waiting) == ("queued", "Queued")


def test_lost_answer_after_youtube_accepted_is_not_a_second_video(queue, google, clock, tmp_path):
    entry = approved(queue, tmp_path)
    online = lose_final_answer(queue, google)
    queue.process()
    waiting = queue.get(entry["id"])
    assert waiting["state"] == "failed" and youtube_upload.stage(waiting)[0] == "retry_scheduled"
    online()
    clock.now = queue.next_wakeup()
    queue.process()
    assert queue.get(entry["id"])["video_id"] in google.videos
    assert len(google.inserts) == 1 and len(google.videos) == 1


def test_video_id_that_could_not_be_saved_is_read_back(queue, google, clock, tmp_path, monkeypatch):
    entry = approved(queue, tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(queue, "_finish", lambda *a: (_ for _ in ()).throw(RuntimeError("disk")))
        queue.process()
    assert queue.get(entry["id"])["video_id"] is None and len(google.videos) == 1
    clock.now = queue.next_wakeup()
    queue.process()
    assert queue.get(entry["id"])["video_id"] == "vid-1" and len(google.inserts) == 1


def expire(google):
    google.expire_sessions = True


def uncertain(queue, google, clock, tmp_path):
    """Every byte was sent, the answer was lost and the session has expired."""
    entry = approved(queue, tmp_path)
    online = lose_final_answer(queue, google)
    queue.process()
    online()
    expire(google)
    clock.now = queue.next_wakeup()
    return entry


def test_expired_session_is_reconciled_with_the_video_on_the_channel(queue, google, clock, tmp_path):
    entry = uncertain(queue, google, clock, tmp_path)
    queue.process()
    done = queue.get(entry["id"])
    assert done["state"] == "uploaded" and done["video_id"] == "vid-1"
    assert len(google.inserts) == 1 and len(google.videos) == 1


def test_uncertain_upload_is_never_sent_again_by_itself(queue, google, clock, tmp_path):
    entry = uncertain(queue, google, clock, tmp_path)
    google.videos["vid-1"]["title"] = "Renamed in YouTube Studio"
    google.videos["vid-1"]["size"] = 1
    queue.process()
    stuck = queue.get(entry["id"])
    assert youtube_upload.stage(stuck) == ("needs_attention", "Needs attention")
    assert "not among the channel's newest uploads" in stuck["error"]
    assert queue.due() == [] and queue.next_wakeup() is None
    for action in (lambda: queue.approve(entry["id"], confirm=True),
                   lambda: queue.cancel(entry["id"]),
                   lambda: queue.update_metadata(entry["id"], {"title": "x"})):
        with pytest.raises(youtube_upload.UploadError):
            action()
    queue.retry(entry["id"])                        # "check again": looks, sends nothing
    queue.process()
    assert queue.get(entry["id"])["state"] == "needs_attention" and len(google.inserts) == 1
    queue.retry(entry["id"], confirm_absent=True)   # the user looked: it is not there
    google.expire_sessions = False
    queue.process()
    assert queue.get(entry["id"])["state"] == "uploaded" and len(google.inserts) == 2


def test_confirming_a_video_is_absent_still_checks_the_channel(queue, google, clock, tmp_path):
    entry = uncertain(queue, google, clock, tmp_path)
    video = google.videos.pop("vid-1")              # YouTube lists it late
    queue.process()
    assert queue.get(entry["id"])["state"] == "needs_attention"
    google.videos["vid-1"] = video
    queue.retry(entry["id"], confirm_absent=True)
    queue.process()
    assert queue.get(entry["id"])["video_id"] == "vid-1" and len(google.inserts) == 1


def test_uncertain_upload_can_be_linked_to_the_users_video(queue, google, clock, tmp_path):
    entry = uncertain(queue, google, clock, tmp_path)
    google.videos["vid-1"]["size"] = 1              # same title, but not certain
    queue.process()
    assert "watch?v=vid-1" in queue.get(entry["id"])["error"]
    google.videos["foreign"] = {**google.videos["vid-1"], "owner": "UC-other"}
    for wrong in ("foreign", "nothing"):
        with pytest.raises(youtube_upload.UploadError, match="not on the connected channel"):
            queue.resolve(entry["id"], wrong)
    assert queue.resolve(entry["id"], "vid-1")["state"] == "uploaded"
    assert len(google.inserts) == 1


def test_a_channel_check_that_fails_is_tried_later_not_guessed(queue, google, clock, tmp_path):
    entry = uncertain(queue, google, clock, tmp_path)
    back = intercept(queue.account, lambda m, u, h, b, send:
                     (503, {}, b"") if "/channels" in u else send())
    queue.process()
    assert youtube_upload.stage(queue.get(entry["id"]))[0] == "retry_scheduled"
    back()
    clock.now = queue.next_wakeup()
    queue.process()
    assert queue.get(entry["id"])["state"] == "uploaded" and len(google.inserts) == 1


def test_stuck_record_of_an_older_version_is_reconciled_first(queue, google, clock, tmp_path):
    # Saved "uploading" for 23 h by a version that recorded neither the bytes
    # sent nor whether the last part went out.
    entry = uncertain(queue, google, clock, tmp_path)
    session = next(iter(google.sessions))

    def old(e):
        for key in ("final_sent", "bytes_sent", "last_progress_at", "session_started_at"):
            e.pop(key, None)
        e.update(state="uploading", session=session, error=None, next_attempt=None)
    queue._mutate(entry["id"], old)
    clock.now += 23 * 3600
    queue.process()
    assert queue.get(entry["id"])["video_id"] == "vid-1" and len(google.inserts) == 1


def test_token_expires_and_google_is_briefly_unavailable(queue, google, clock, tmp_path):
    entry = approved(queue, tmp_path, size=60_000)
    chunks, refused = [], []

    def handler(method, url, headers, body, send):
        if is_chunk(method, headers):
            chunks.append(1)
            if len(chunks) == 2:
                google.access_expires = 0            # expires in the middle
        if url == youtube_upload.youtube_auth.TOKEN_URI and not refused:
            refused.append(1)
            return 503, {}, b""
        return send()
    intercept(queue.account, handler)
    queue.process()
    assert queue.get(entry["id"])["state"] == "uploaded"
    assert len(google.inserts) == 1 and refused and session_data(google) == [file_bytes(entry)]


@pytest.mark.parametrize("value,slept", [("30", 30), ("5", 5)])
def test_short_retry_after_is_respected(queue, google, tmp_path, value, slept):
    entry = approved(queue, tmp_path)
    answers = iter([(429, {"retry-after": value}, b"")])
    intercept(queue.account, lambda m, u, h, b, send:
              next(answers, None) or send() if is_chunk(m, h) else send())
    queue.process()
    assert queue.get(entry["id"])["state"] == "uploaded" and queue.sleeps == [slept]


@pytest.mark.parametrize("as_date", [False, True])
def test_long_retry_after_frees_the_lane_for_other_clips(queue, google, clock, tmp_path, as_date):
    from email.utils import formatdate
    first = approved(queue, tmp_path, "a.mp4", 1001)
    second = approved(queue, tmp_path, "b.mp4", 1002)
    value = formatdate(clock.now + 7200, usegmt=True) if as_date else "7200"
    back = intercept(queue.account, lambda m, u, h, b, send:
                     (429, {"retry-after": value}, b"") if u.endswith("/1") else send())
    queue.process()
    waiting = queue.get(first["id"])
    assert waiting["next_attempt"] == clock.now + 7200 and queue.sleeps == []
    assert youtube_upload.stage(waiting) == ("retry_scheduled", "Retry scheduled")
    assert queue.get(second["id"])["state"] == "uploaded"
    back()
    clock.now += 7200
    queue.process()
    assert states(queue) == ["uploaded"] * 2 and len(google.inserts) == 2


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_server_errors_are_retried_on_the_same_session(queue, google, tmp_path, status):
    entry = approved(queue, tmp_path)
    google.chunk_failures = [status, status]
    queue.process()
    assert queue.get(entry["id"])["state"] == "uploaded" and len(google.inserts) == 1


def test_a_server_that_never_takes_the_bytes_does_not_hold_the_lane(queue, google, tmp_path):
    first = approved(queue, tmp_path, "a.mp4", 40_000)
    second = approved(queue, tmp_path, "b.mp4", 1002)
    intercept(queue.account, lambda m, u, h, b, send:
              (308, {}, b"") if u.endswith("/1") else send())     # "nothing received", forever
    queue.process()
    assert youtube_upload.stage(queue.get(first["id"]))[0] == "retry_scheduled"
    assert queue.get(second["id"])["state"] == "uploaded"


def test_hours_without_progress_end_the_attempt(queue, google, clock, tmp_path):
    entry = approved(queue, tmp_path)
    tries = []

    def handler(method, url, headers, body, send):
        if is_chunk(method, headers):
            tries.append(1)
            clock.now += youtube_upload.STALL_AFTER + 1
            raise TimeoutError("timed out")
        return send()
    intercept(queue.account, handler)
    queue.process()
    assert youtube_upload.stage(queue.get(entry["id"]))[0] == "retry_scheduled" and len(tries) == 1


def test_a_refused_clip_reports_why_and_the_rest_upload(queue, google, tmp_path):
    entries = [approved(queue, tmp_path, f"{n}.mp4", 1000 + n) for n in range(1, 6)]
    queue._mutate(entries[1]["id"], lambda e: e["metadata"].update(title="BAD"))

    def handler(method, url, headers, body, send):
        if method == "POST" and b'"BAD"' in (body or b""):
            return 400, {}, b'{"error": {"errors": [{"reason": "invalidTitle"}]}}'
        return send()
    intercept(queue.account, handler)
    queue.process()
    assert states(queue) == ["uploaded", "failed", "uploaded", "uploaded", "uploaded"]
    refused = queue.get(entries[1]["id"])
    assert "Edit the title" in refused["error"] and refused["next_attempt"] is None
    assert youtube_upload.stage(refused) == ("failed", "Failed")


def test_daily_limit_explains_every_waiting_clip_and_continues_next_day(queue, google, clock,
                                                                        tmp_path):
    for n in range(1, 11):
        approved(queue, tmp_path, f"{n}.mp4", 1000 + n)     # Chopify's default limit is 6
    queue.process()
    assert states(queue).count("uploaded") == 6
    waiting = [e for e in queue.entries() if e["state"] != "uploaded"]
    assert all("limit of 6 upload" in e["error"] and e["next_attempt"] for e in waiting)
    assert len(google.inserts) == 6
    clock.now = min(e["next_attempt"] for e in waiting)
    queue.process()
    assert states(queue) == ["uploaded"] * 10 and len(google.inserts) == 10


def test_pausing_stops_after_the_running_clip(queue, google, tmp_path):
    for n in (1, 2, 3):
        approved(queue, tmp_path, f"{n}.mp4", 1000 + n)
    queue.process(stop=lambda: len(google.videos) >= 1)
    assert states(queue) == ["uploaded", "queued", "queued"]
    assert queue.next_wakeup() is not None, "they are not forgotten"


def test_new_title_on_an_unfinished_upload_is_the_one_youtube_gets(queue, google, clock, tmp_path):
    entry = approved(queue, tmp_path)
    google.chunk_failures = [503] * 50
    queue.process()
    google.chunk_failures = []
    queue.approve(entry["id"], {"title": "Better title"}, confirm=True)
    queue.process()
    assert [v["title"] for v in google.videos.values()] == ["Better title"]


# ============================================================== YouTube processing

def test_long_processing_is_neither_published_nor_failed(queue, google, clock, tmp_path):
    entry = approved(queue, tmp_path)
    google.processing = True
    queue.process()
    checks = 0
    end = clock.now + 3 * 86400
    while clock.now < end:
        queue.check_processing()
        checks += 1
        assert youtube_upload.stage(queue.get(entry["id"])) == ("processing",
                                                                "Processing on YouTube")
        assert queue.next_wakeup() > clock.now, "no busy loop"
        clock.now = queue.next_wakeup()
    assert checks < 60
    google.processing = False
    queue.check_processing()
    assert youtube_upload.stage(queue.get(entry["id"])) == ("published", "On YouTube (private)")
    assert queue.next_wakeup() is None


@pytest.mark.parametrize("video,stage", [
    ({"privacy": "public"}, ("published", "Published")),
    ({"privacy": "unlisted"}, ("published", "Published (unlisted)")),
    ({"status": "rejected", "extra": {"rejectionReason": "duplicate"}},
     ("failed", "Rejected by YouTube")),
    ({"status": "failed", "extra": {"failureReason": "codec"}},
     ("failed", "YouTube could not process it"))])
def test_the_status_is_what_youtube_reports(queue, google, tmp_path, video, stage):
    entry = approved(queue, tmp_path)
    queue.process()
    assert youtube_upload.stage(queue.get(entry["id"]))[0] == "processing"
    google.videos["vid-1"].update(video)
    queue.check_processing()
    done = queue.get(entry["id"])
    assert youtube_upload.stage(done) == stage
    reason = next(iter(video.get("extra", {}).values()), None)
    assert (reason in done["error"]) if reason else done["error"] is None


# ============================================================ restarts and workers

def test_two_workers_never_send_the_same_clip(connected, google, clock, tmp_path):
    workers = [queue_for(connected, clock) for _ in range(3)]
    for n in range(1, 11):
        approved(workers[0], tmp_path, f"{n}.mp4", 20_000 + n)
    workers[0].update_settings({"max_uploads_per_day": 50})
    threads = [threading.Thread(target=w.process) for w in workers]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    workers[0].process()
    entries = workers[0].entries()
    assert states(workers[0]) == ["uploaded"] * 10
    assert len(google.inserts) == len(google.videos) == 10
    assert len({e["video_id"] for e in entries}) == 10
    # no session ever carried another clip's bytes
    assert sorted(session_data(google)) == sorted(file_bytes(e) for e in entries)


CHILD = """
import sys, time
sys.path[:0] = [{repo!r}, {tests!r}]
from test_youtube import Clock, queue_for
from youtube_auth import YouTubeAccount
def http(method, url, headers=None, body=None, timeout=60):
    if method == "POST":
        return 200, {{"location": "https://upload.example/session/1"}}, b""
    print("sending", flush=True)
    time.sleep(120)
clock = Clock()
queue_for(YouTubeAccount({config!r}, http=http, clock=clock), clock).process()
"""


def test_worker_process_killed_while_uploading(queue, google, tmp_path):
    entry = approved(queue, tmp_path)
    code = CHILD.format(repo=str(REPO), tests=str(REPO / "tests"), config=str(queue.dir))
    child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "sending"
        # alive: nobody else may touch this upload
        assert queue.get(entry["id"])["state"] == "uploading"
        queue.release_interrupted()
        assert queue.process() == [] and queue.get(entry["id"])["state"] == "uploading"
        with pytest.raises(youtube_upload.UploadError, match="running right now"):
            queue.retry(entry["id"])
    finally:
        child.kill()
        child.wait(10)
    google.sessions["https://upload.example/session/1"] = {
        "size": 50_000, "data": file_bytes(entry)[:16_384], "done": False,
        "meta": {"snippet": {"title": "t"}, "status": {"privacyStatus": "private"}}}
    queue.release_interrupted()
    assert youtube_upload.stage(queue.get(entry["id"])) == ("queued", "Queued"), "not active"
    queue.release_interrupted()                       # safe to repeat
    queue.process()
    assert queue.get(entry["id"])["state"] == "uploaded"
    assert google.inserts == [], "the saved session was resumed"


def test_studio_restart_resumes_every_clip_once(connected, google, clock, tmp_path, monkeypatch):
    import dashboard
    import share
    queue = queue_for(connected, clock)
    queue.update_settings({"max_uploads_per_day": 50})
    entries = [approved(queue, tmp_path, f"{n}.mp4", 40_000 + n) for n in range(1, 6)]
    queue.process(stop=lambda: len(google.videos) >= 1)
    # the second clip was half sent when the computer went down
    monkeypatch.setattr(queue, "_save_progress", lambda *a: (_ for _ in ()).throw(SystemExit()))
    with pytest.raises(SystemExit):
        queue.process()
    assert states(queue) == ["uploaded", "uploading", "queued", "queued", "queued"]
    monkeypatch.setenv("CHOPIFY_CONFIG", str(connected.dir))
    monkeypatch.setattr(youtube_upload.youtube_auth, "http_request", google)
    connected.clock = google.clock = time.time
    connected.access_token(force_refresh=True)
    httpd = dashboard.make_server(tmp_path / "projects", port=0)
    try:
        uploads = httpd.app.uploads
        assert wait_for(lambda: all(youtube_upload.stage(e)[0] == "published"
                                    for e in uploads.entries()), 40), states(uploads)
        assert len(google.inserts) == 5 and len(google.videos) == 5
        assert google.sessions["https://upload.example/session/2"]["data"] == file_bytes(entries[1])
        rows = share.history(httpd.app.root, uploads)
        assert {r["upload_id"] for r in rows} == {e["id"] for e in entries} and len(rows) == 5
        assert {r["label"] for r in rows} == {"On YouTube (private)"}
    finally:
        httpd.server_close()
        httpd.app.close()


def test_paused_studio_does_not_show_a_dead_upload_as_active(studio, tmp_path):
    entry = approved(studio.uploads, tmp_path)
    studio.uploads._mutate(entry["id"], lambda e: e.update(state="uploading", session="s"))
    studio.settings.update({"uploads_paused": True})
    studio.kick_uploads()
    assert studio.uploads.get(entry["id"])["state"] == "queued"


def test_an_unreadable_queue_file_is_never_replaced(queue, tmp_path):
    approved(queue, tmp_path)
    path = queue.dir / youtube_upload.QUEUE_FILE
    path.write_text('{"entries": [{"id": "cut off', encoding="utf-8")
    with pytest.raises(youtube_upload.UploadError, match="could not be read"):
        queue.draft("p", make_clip(tmp_path, "b.mp4", 999), {"title": "b"})
    with pytest.raises(youtube_upload.StoreBusy):
        queue.process()
    assert path.read_text(encoding="utf-8").startswith('{"entries": [{"id": "cut off')


def test_publishing_jobs_survive_being_read_while_they_are_saved(tmp_path):
    from publishing.queue import PublishQueue
    queue = PublishQueue(tmp_path, {})
    first = queue.submit("x", "p", "a.mp4", "a.mp4", {"id": "1"}, {}, sha256="0")
    stop, missing = threading.Event(), []

    def reader():
        while not stop.is_set():
            if not any(j["id"] == first["id"] for j in queue.jobs()):
                missing.append(1)
    threads = [threading.Thread(target=reader) for _ in range(3)]
    [t.start() for t in threads]
    try:
        for n in range(1, 60):
            queue.submit("x", "p", "a.mp4", "a.mp4", {"id": "1"}, {}, sha256=str(n))
    finally:
        stop.set()
        [t.join(10) for t in threads]
    assert not missing and len(queue.jobs()) == 60
    queue.path.write_text('[{"id": "cut off', encoding="utf-8")
    with pytest.raises(ValueError, match="could not be read"):
        queue.submit("x", "p", "a.mp4", "a.mp4", {"id": "1"}, {}, sha256="x")
    assert queue.path.read_text(encoding="utf-8") == '[{"id": "cut off'


def test_a_cut_answer_is_a_network_error_for_every_caller():
    server = socket.create_server(("127.0.0.1", 0))

    def answer():
        conn, _ = server.accept()
        conn.recv(4096)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\nshort")
        conn.close()
    threading.Thread(target=answer, daemon=True).start()
    with server, pytest.raises(OSError):
        youtube_upload.youtube_auth.http_request(
            "GET", f"http://127.0.0.1:{server.getsockname()[1]}/", timeout=5)


# ==================================================================== history

def test_history_retry_of_an_uncertain_upload_needs_your_confirmation(studio, google):
    [job] = publish_clips(studio, 1)
    pub = studio.publisher
    assert wait_for(lambda: pub.queue.get(job)["state"] == S.PUBLISHED)
    [entry] = studio.uploads.entries()
    google.videos.clear()
    studio.uploads._mutate(entry["id"], lambda e: e.update(
        state="needs_attention", video_id=None, url=None, session=None, final_sent=True))
    pub.queue.follow(job, "test")
    pub.kick()
    assert wait_for(lambda: pub.queue.get(job)["state"] == S.NEEDS_ATTENTION)
    pub.retry(job)                                      # checks again, sends nothing
    assert wait_for(lambda: states(studio.uploads) == ["needs_attention"]
                    and pub.queue.get(job)["state"] == S.NEEDS_ATTENTION)
    assert len(google.inserts) == 1
    pub.retry(job, confirm_checked=True)
    assert wait_for(lambda: pub.queue.get(job)["state"] == S.PUBLISHED)
    assert len(google.inserts) == 2 and len(pub.queue.jobs()) == 1
    assert len(studio.uploads.entries()) == 1


def test_job_waits_with_its_upload_instead_of_giving_up(studio, google):
    studio.uploads.update_settings({"max_uploads_per_day": 0})
    [job] = publish_clips(studio, 1)
    pub = studio.publisher
    assert wait_for(lambda: pub.queue.get(job)["state"] == S.RATE_LIMITED)
    for _ in range(10):                                  # more checks than MAX_ATTEMPTS
        pub.queue.step(job)
    waiting = pub.queue.get(job)
    assert waiting["state"] == S.RATE_LIMITED and "per day is reached" in waiting["detail"]
    studio.uploads.update_settings({"max_uploads_per_day": 5})
    pub.retry(job)
    assert wait_for(lambda: pub.queue.get(job)["state"] == S.PUBLISHED)
    assert len(google.inserts) == 1


# ========================================== edits after a failure: what YouTube really gets

def offline_puts(queue):
    """The network dies for every PUT: YouTube gets no byte, Chopify cannot know."""
    def handler(method, url, headers, body, send):
        if method == "PUT":
            raise ConnectionResetError("offline")
        return send()
    return intercept(queue.account, handler)


def edit(queue, entry, **changes):
    """What Publish does after the user changed something."""
    return queue.approve(entry["id"], {**queue.get(entry["id"])["metadata"], **changes},
                         confirm=True)


def to_the_end(queue, clock, steps=6):
    """Let the worker run whenever it asks to; returns the labels on the way."""
    seen = []
    for _ in range(steps):
        queue.process()
        queue.check_processing()
        seen += [youtube_upload.stage(e, clock.now)[1] for e in queue.entries()]
        if queue.next_wakeup() is None:
            break
        clock.now = max(clock.now, queue.next_wakeup())
    return seen


def on_channel(google):
    return [(v["privacy"], v["title"]) for v in google.videos.values()]


@pytest.mark.parametrize("size", [9_000, 50_000])        # one part; several parts
@pytest.mark.parametrize("first,then", [("public", "private"), ("private", "public")])
def test_changed_privacy_after_a_network_failure_is_what_youtube_gets(
        queue, google, clock, tmp_path, size, first, then):
    entry = approved(queue, tmp_path, size=size)
    queue._mutate(entry["id"], lambda e: e["metadata"].update(privacy=first))
    online = offline_puts(queue)
    queue.process()
    online()
    edit(queue, entry, privacy=then)
    labels = to_the_end(queue, clock)
    assert [p for p, _ in on_channel(google)] == [then], "one video, with the new choice"
    done = queue.get(entry["id"])
    assert done["privacy_status"] == then
    assert labels[-1] == {"private": "On YouTube (private)", "public": "Published"}[then]
    assert session_data(google)[0] == b"", "nothing more went to the old session"


def test_privacy_changed_several_times_uses_the_last_choice(queue, google, clock, tmp_path):
    entry = approved(queue, tmp_path, size=9_000)         # private
    online = offline_puts(queue)
    queue.process()
    for choice in ("public", "unlisted", "public", "unlisted"):
        edit(queue, entry, privacy=choice)
        queue.process()
    online()
    to_the_end(queue, clock)
    assert [p for p, _ in on_channel(google)] == ["unlisted"]


def test_saving_an_edit_while_a_retry_waits_needs_a_new_approval(queue, google, clock, tmp_path):
    entry = approved(queue, tmp_path, size=9_000)
    online = offline_puts(queue)
    queue.process()
    online()
    saved = queue.update_metadata(entry["id"], {**entry["metadata"], "privacy": "public"})
    assert saved["state"] == "draft" and queue.next_wakeup() is None
    clock.now += 86400
    queue.process()
    assert google.videos == {}, "saved only: nothing becomes public by itself"
    queue.approve(entry["id"], confirm=True)
    to_the_end(queue, clock)
    assert [p for p, _ in on_channel(google)] == ["public"]


def test_privacy_changed_back_continues_the_same_upload(queue, google, clock, tmp_path):
    entry = approved(queue, tmp_path, size=9_000)
    online = offline_puts(queue)
    queue.process()
    online()
    queue.update_metadata(entry["id"], {**entry["metadata"], "privacy": "public"})
    edit(queue, entry, privacy="private")
    queue.process()
    assert [p for p, _ in on_channel(google)] == ["private"] and len(google.inserts) == 1


@pytest.mark.parametrize("session_lost", [False, True])
def test_a_video_that_went_up_before_the_edit_shows_its_real_privacy(
        queue, google, clock, tmp_path, session_lost):
    entry = approved(queue, tmp_path)
    queue._mutate(entry["id"], lambda e: e["metadata"].update(privacy="public"))
    online = lose_final_answer(queue, google)
    queue.process()
    online()
    google.expire_sessions = session_lost
    edit(queue, entry, privacy="private", title="A new title")
    labels = to_the_end(queue, clock, steps=2)
    done = queue.get(entry["id"])
    assert done["video_id"] == "vid-1" and len(google.inserts) == 1, "never a second copy"
    assert youtube_upload.stage(done) == ("needs_attention", "Public on YouTube, you chose private")
    assert "YouTube Studio" in done["error"]
    assert not any("Published" in label or "(private)" in label for label in labels)
    google.videos["vid-1"]["privacy"] = "private"         # the user changed it there
    clock.now = queue.next_wakeup()
    queue.check_processing()
    done = queue.get(entry["id"])
    assert youtube_upload.stage(done) == ("published", "On YouTube (private)")
    assert done["error"] is None and queue.next_wakeup() is None


def test_an_earlier_attempt_that_arrives_late_is_not_uploaded_again(queue, google, clock, tmp_path):
    entry = approved(queue, tmp_path, size=9_000)
    online = offline_puts(queue)
    queue.process()
    online()
    edit(queue, entry, privacy="unlisted")
    queue.process()
    waiting = queue.get(entry["id"])
    assert youtube_upload.stage(waiting)[0] == "retry_scheduled" and len(google.inserts) == 1
    assert waiting["next_attempt"] == waiting["final_sent_at"] + youtube_upload.SETTLE
    google._accept(next(iter(google.sessions)))           # it was still on its way
    to_the_end(queue, clock)
    assert len(google.videos) == 1 and queue.get(entry["id"])["video_id"] == "vid-1"


def test_restart_during_recovery_keeps_the_edit_and_the_evidence(connected, google, clock, tmp_path):
    queue = queue_for(connected, clock)
    entry = approved(queue, tmp_path, size=9_000)
    queue._mutate(entry["id"], lambda e: e["metadata"].update(privacy="public"))
    online = offline_puts(queue)
    queue.process()
    online()
    edit(queue, entry, privacy="private")
    queue.process()                                       # waits for the earlier attempt
    queue._mutate(entry["id"], lambda e: e.update(state="uploading"))      # killed here
    again = queue_for(connected, clock)                   # a new Studio, only the files
    to_the_end(again, clock)
    assert [p for p, _ in on_channel(google)] == ["private"]
    assert youtube_upload.stage(again.get(entry["id"])) == ("published", "On YouTube (private)")


def test_restart_after_the_session_was_lost_still_looks_at_the_channel(connected, google, clock,
                                                                       tmp_path):
    queue = queue_for(connected, clock)
    entry = uncertain(queue, google, clock, tmp_path)
    queue._mutate(entry["id"], youtube_upload._drop_session)
    queue._mutate(entry["id"], lambda e: e.update(state="uploading"))      # killed here
    google.expire_sessions = False
    queue_for(connected, clock).process()
    assert queue.get(entry["id"])["video_id"] == "vid-1" and len(google.inserts) == 1


def test_visibility_is_never_claimed_without_youtubes_answer(queue, google, clock, tmp_path):
    entry = approved(queue, tmp_path)
    queue.process()
    queue._mutate(entry["id"], lambda e: e.update(youtube_status="processed",
                                                  privacy_status=None, next_check=None))
    unknown = queue.get(entry["id"])                      # as saved by an older version
    assert youtube_upload.stage(unknown) == ("processing", "On YouTube, visibility not confirmed")
    assert queue.to_verify() == [entry["id"]], "asked again"
    queue.check_processing()
    assert youtube_upload.stage(queue.get(entry["id"])) == ("published", "On YouTube (private)")


# ======================================================= the last part was sent: no second copy

def lagging_then_gone(queue, google):
    """The reproduced duplicate: YouTube stores the last part but its answer is
    lost, then reports that part as missing, then no longer knows the session."""
    finals = []

    def handler(method, url, headers, body, send):
        if method != "PUT" or not url.endswith("/1"):
            return send()
        if is_final(method, headers):
            finals.append(1)
            if len(finals) == 1:
                send()
                raise ConnectionResetError("answer lost")
            return 404, {}, b""
        if finals and is_chunk(method, headers):
            end = headers["Content-Range"].split("-")[1].split("/")[0]
            return 308, {"range": f"bytes=0-{end}"}, b""
        if finals:
            return 308, {"range": "bytes=0-16383"}, b""
        return send()
    intercept(queue.account, handler)
    return finals


def test_a_session_that_forgets_the_last_part_is_not_a_second_video(queue, google, clock, tmp_path):
    entry = approved(queue, tmp_path)
    finals = lagging_then_gone(queue, google)
    to_the_end(queue, clock)
    assert len(finals) == 2, "the unusual timing really happened"
    assert len(google.videos) == 1 and len(google.inserts) == 1
    assert queue.get(entry["id"])["video_id"] == "vid-1"


def test_the_same_with_a_channel_that_lists_the_video_late(queue, google, clock, tmp_path):
    entry = approved(queue, tmp_path)
    lagging_then_gone(queue, google)
    listed, google._list_videos = google._list_videos, lambda q: (200, {}, b'{"items": []}')
    queue.process()
    stuck = queue.get(entry["id"])
    assert stuck["state"] == "needs_attention" and stuck["final_sent"] is True
    assert queue.next_wakeup() is None and len(google.inserts) == 1
    google._list_videos = listed
    queue.retry(entry["id"])
    queue.process()
    assert queue.get(entry["id"])["video_id"] == "vid-1" and len(google.inserts) == 1


def test_a_session_lost_before_the_last_part_simply_starts_over(queue, google, tmp_path):
    entry = approved(queue, tmp_path)

    def handler(method, url, headers, body, send):
        if url.endswith("/1") and is_chunk(method, headers) and not is_final(method, headers):
            return 404, {}, b""
        return send()
    intercept(queue.account, handler)
    queue.process()
    assert queue.get(entry["id"])["video_id"] == "vid-2" and len(google.videos) == 1


def test_retries_pressed_together_upload_once(studio, google, tmp_path):
    entries = [approved(studio.uploads, tmp_path, f"{n}.mp4", 5000 + n) for n in range(6)]
    for entry in entries:
        studio.uploads._mutate(entry["id"], lambda e: e.update(state="failed", error="x"))

    def press(entry):
        try:
            studio.uploads.retry(entry["id"])
            studio.kick_uploads()
        except youtube_upload.UploadError:
            pass                                          # it runs already
    threads = [threading.Thread(target=press, args=(e,)) for e in entries for _ in range(4)]
    [t.start() for t in threads]
    [t.join(20) for t in threads]
    assert wait_for(lambda: states(studio.uploads) == ["uploaded"] * 6, 40), states(studio.uploads)
    assert len(google.videos) == 6 and len(google.inserts) == 6


# ============================================================ files other programs hold

@contextmanager
def windows_lock(path):
    """An antivirus or backup program has the file open without sharing it."""
    open_file = ctypes.WinDLL("kernel32").CreateFileW
    open_file.restype = ctypes.c_void_p
    for _ in range(500):
        handle = open_file(str(path), 0x80000000, 0, None, 3, 0, None)
        if handle != ctypes.c_void_p(-1).value:
            break
        time.sleep(0.005)
    else:
        raise RuntimeError("the test could not lock the file")
    try:
        yield
    finally:
        ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(handle))


on_windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")


@on_windows
@pytest.mark.parametrize("moment", ["saving the result", "looking for the next clip"])
def test_a_locked_queue_file_does_not_stop_the_waiting_clips(studio, google, tmp_path, monkeypatch,
                                                             moment):
    queue = studio.uploads
    monkeypatch.setattr(studio, "UPLOADS_BUSY_RETRY", 1)
    for n in (1, 2, 3):
        approved(queue, tmp_path, f"{n}.mp4", 1000 + n)
    before, locked = {e["id"] for e in queue.entries()}, threading.Event()

    def hold():
        with windows_lock(queue.dir / youtube_upload.QUEUE_FILE):
            locked.set()
            time.sleep(4)

    def lock_once():
        if not locked.is_set():
            threading.Thread(target=hold).start()
            assert locked.wait(10)
    if moment == "saving the result":
        accept = google._accept
        monkeypatch.setattr(google, "_accept", lambda url: (accept(url), lock_once())[0])
    else:
        finish = queue._finish
        monkeypatch.setattr(queue, "_finish", lambda *a: (finish(*a), lock_once())[0])
    studio.kick_uploads()                                 # once: nobody presses anything again

    def all_there():
        try:
            return states(queue) == ["uploaded"] * 3
        except youtube_upload.StoreBusy:
            return False
    assert wait_for(all_there, 60), states(queue)
    assert {e["id"] for e in queue.entries()} == before
    assert len(google.videos) == 3 and len(google.inserts) == 3


@on_windows
def test_a_locked_file_is_an_error_not_an_empty_queue(studio, tmp_path):
    queue = studio.uploads
    approved(queue, tmp_path)
    queue.record_api_call("general", 7)
    with windows_lock(queue.dir / youtube_upload.QUEUE_FILE):
        for read in (queue.entries, queue.due, queue.next_wakeup, queue.to_verify):
            with pytest.raises(youtube_upload.StoreBusy):
                read()
        studio.kick_uploads()
        assert studio.upload_timer is not None, "tried again without any click"
    with windows_lock(queue.dir / youtube_upload.USAGE_FILE):
        with pytest.raises(youtube_upload.StoreBusy):
            queue.record_api_call("general", 1)
    assert queue.usage()["general_units"] == 7, "today's count is not reset"


def test_a_publishing_job_waits_for_a_busy_upload_queue(studio, google, monkeypatch):
    [job] = publish_clips(studio, 1)
    pub = studio.publisher
    assert wait_for(lambda: pub.queue.get(job)["state"] == S.PUBLISHED)
    with monkeypatch.context() as patch:
        patch.setattr(studio.uploads, "entries", lambda: (_ for _ in ()).throw(
            youtube_upload.StoreBusy("in use")))
        pub.queue.follow(job, "test")
        pub.queue.step(job)
        assert pub.queue.get(job)["state"] in S.ACTIVE
    pub.queue.follow(job, "test")
    pub.kick()
    assert wait_for(lambda: pub.queue.get(job)["state"] == S.PUBLISHED)


# ====================================================== when YouTube refuses to answer

def answer(status, reason):
    return status, {}, (b'{"error": {"errors": [{"reason": "%s"}]}}' % reason.encode())


@pytest.mark.parametrize("where", ["/channels", "/playlistItems", "fileDetails"])
@pytest.mark.parametrize("status,reason", [(403, "forbidden"), (400, "invalidParameter"),
                                           (403, "insufficientPermissions")])
def test_a_refused_channel_check_asks_the_user(queue, google, clock, tmp_path, where, status,
                                               reason):
    entry = uncertain(queue, google, clock, tmp_path)
    allowed = intercept(queue.account, lambda m, u, h, b, send:
                        answer(status, reason) if where in u else send())
    queue.process()
    stuck = queue.get(entry["id"])
    assert youtube_upload.stage(stuck) == ("needs_attention", "Needs attention")
    assert reason in stuck["error"] and queue.next_wakeup() is None, "not asked again and again"
    assert len(google.inserts) == 1
    if where != "/channels":                              # linking still works by hand
        assert queue.resolve(entry["id"], "vid-1")["state"] == "uploaded"
        return
    with pytest.raises(youtube_upload.UploadError):
        queue.resolve(entry["id"], "vid-1")
    google.videos.clear()
    google.expire_sessions = False
    queue.retry(entry["id"], confirm_absent=True)         # the user looked: not there
    queue.process()
    assert queue.get(entry["id"])["state"] == "uploaded" and len(google.videos) == 1
    allowed()


@pytest.mark.parametrize("status,reason", [(500, "backendError"), (503, "x"), (429, "x"),
                                           (403, "rateLimitExceeded")])
def test_a_temporary_channel_problem_is_tried_again(queue, google, clock, tmp_path, status, reason):
    entry = uncertain(queue, google, clock, tmp_path)
    back = intercept(queue.account, lambda m, u, h, b, send:
                     answer(status, reason) if "/playlistItems" in u else send())
    queue.process()
    assert youtube_upload.stage(queue.get(entry["id"]))[0] == "retry_scheduled"
    assert queue.next_wakeup() == clock.now + youtube_upload.AUTO_RETRY_DELAY
    back()
    clock.now = queue.next_wakeup()
    queue.process()
    assert queue.get(entry["id"])["state"] == "uploaded" and len(google.inserts) == 1


def test_a_used_up_quota_waits_for_the_reset(queue, google, clock, tmp_path):
    entry = uncertain(queue, google, clock, tmp_path)
    asked = []

    def handler(method, url, headers, body, send):
        if "/playlistItems" in url:
            asked.append(1)
            return answer(403, "quotaExceeded")
        return send()
    intercept(queue.account, handler)
    queue.process()
    assert queue.get(entry["id"])["next_attempt"] == youtube_upload.next_quota_reset(clock.now)
    assert len(asked) == 1 and len(google.inserts) == 1


def test_a_refused_session_after_the_last_part_asks_the_user(queue, google, clock, tmp_path):
    entry = approved(queue, tmp_path)
    online = lose_final_answer(queue, google)
    queue.process()
    online()
    clock.now = queue.next_wakeup()
    intercept(queue.account, lambda m, u, h, b, send:
              answer(403, "forbidden") if m == "PUT" and u.endswith("/1") else send())
    queue.process()
    stuck = queue.get(entry["id"])
    assert stuck["state"] == "needs_attention" and queue.next_wakeup() is None
    queue.retry(entry["id"], confirm_absent=True)         # still looks before sending
    queue.process()
    assert queue.get(entry["id"])["video_id"] == "vid-1" and len(google.inserts) == 1
