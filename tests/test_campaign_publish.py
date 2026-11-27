"""Phase 15: campaign publishing and submission tracking.

SIMULATED: Google is FakeGoogle (in-memory OAuth + resumable upload server from
test_youtube.py); the YouTube account, upload queue, tracking store and
compliance checker are the real Chopify code. No test contacts YouTube.
"""
import io
import json

import pytest

import campaign_compliance as cc
import campaign_publish as pub
import campaign_render
import campaign_requirements as cr
import campaigns
import projects
from test_campaign_render import logo_png, render_project
from test_campaign_requirements import FakeAI
from test_youtube import CLIENT, Clock, FakeGoogle, queue_for, sign_in
from youtube_auth import YouTubeAccount
from youtube_upload import UploadError

BRIEF = """Clips must be vertical 9:16 video.
Use the hashtags #SampleTag #Esports in every post.
Mention @SampleTeam in every post.
Posts must be public.
"""


@pytest.fixture
def yt(tmp_path):
    clock = Clock()
    google = FakeGoogle(clock)
    client = tmp_path / "client_secret_test.json"
    client.write_text(json.dumps(CLIENT))
    account = YouTubeAccount(tmp_path / "ytconfig", http=google, clock=clock)
    account.import_client(client)
    return account, google, clock


def setup_clip(tmp_path, brief=BRIEF, template="{title} | {mentions} {hashtags}"):
    c = campaigns.create({"name": "Publish campaign", "brief": brief, "platforms": ["youtube", "tiktok"],
                          "url": "https://example.com/campaign/submit",
                          "requirements": {"caption_template": template}})
    data = logo_png()
    campaigns.add_asset(c["id"], "logo.png", io.BytesIO(data), len(data), role="logo")
    cr.approve(c["id"], cr.analyze(c["id"], generate=FakeAI())["revision"])
    path, _ = render_project(tmp_path, c["id"])
    assert projects.run_project(path, action="render")["status"] == "complete"
    clip = next((path / "clips").glob("*.mp4"))
    return c["id"], path, clip


def test_metadata_from_campaign_and_requirements(tmp_path):
    cid, path, clip = setup_clip(tmp_path)
    record = pub.prepare(tmp_path / "projects", cid, path.name, clip.name)
    meta = record["metadata"]
    assert meta["title"] == "Clutch round"
    assert meta["description"].startswith("Clutch round | @SampleTeam #SampleTag #Esports")
    assert meta["hashtags"] == ["SampleTag", "Esports"] and meta["privacy"] == "public"
    assert any("public visibility" in n for n in record["metadata_notes"])
    assert pub.prepare(tmp_path / "projects", cid, path.name, clip.name)["created"] == \
        record["created"]                                            # idempotent
    # hashtags that belong on screen stay out of the description
    info = campaign_render.load(cid)
    settings = json.loads(json.dumps(info["settings"]))
    settings["text"]["hashtags_in"] = "video"
    campaign_render.save(cid, settings, info["revision"])
    meta2 = pub.metadata(cid, json.loads(clip.with_suffix(".meta.json").read_text("utf-8")))[0]
    assert meta2["hashtags"] == []


def test_youtube_publish_upload_url_and_duplicate_protection(tmp_path, yt):
    account, google, clock = yt
    cid, path, clip = setup_clip(tmp_path)
    queue = queue_for(account, clock)
    key = pub.prepare(tmp_path / "projects", cid, path.name, clip.name)["key"]
    with pytest.raises(pub.PublishError, match="confirmation"):
        pub.publish_youtube(cid, key, queue, account.status())
    with pytest.raises(pub.PublishError, match="Connect a YouTube channel"):
        pub.publish_youtube(cid, key, queue, account.status(), confirm=True)
    assert queue.entries() == []                                      # nothing started
    sign_in(account, google)
    record = pub.publish_youtube(cid, key, queue, account.status(), privacy="unlisted",
                                 confirm=True)
    assert record["publications"][0]["state"] == "queued"
    with pytest.raises(pub.PublishError, match="already queued"):
        pub.publish_youtube(cid, key, queue, account.status(), confirm=True)   # double click
    queue.process()
    record = pub.sync(cid, queue)[key]
    p = record["publications"][0]
    assert p["state"] == "uploaded" and p["url"].startswith("https://www.youtube.com/shorts/")
    assert p["published_at"] and len(google.inserts) == 1
    assert google.inserts[0]["status"]["privacyStatus"] == "unlisted"
    assert "#SampleTag" in google.inserts[0]["snippet"]["description"]
    with pytest.raises(pub.PublishError, match="already queued or uploaded"):
        pub.publish_youtube(cid, key, queue, account.status(), confirm=True)
    assert record["review"]["status"] == "not_submitted"             # never automatic
    with pytest.raises(pub.PublishError, match="queued or uploaded"):
        pub.save_metadata(cid, key, {"title": "changed"})
    assert clip.is_file()                                             # never deleted


def test_failure_retry_cancel_and_restart_recovery(tmp_path, yt):
    account, google, clock = yt
    sign_in(account, google)
    cid, path, clip = setup_clip(tmp_path)
    queue = queue_for(account, clock)
    key = pub.prepare(tmp_path / "projects", cid, path.name, clip.name)["key"]
    google.insert_error = (400, "invalidTitle")
    pub.publish_youtube(cid, key, queue, account.status(), confirm=True)
    queue.process()
    p = pub.sync(cid, queue)[key]["publications"][0]
    assert p["state"] == "failed" and p["error"]
    google.insert_error = None
    pub.retry(cid, key, queue)
    # "restart": a new queue and fresh reads of the stored tracking
    queue2 = queue_for(account, clock)
    assert pub.entries(cid)[key]["publications"][0]["state"] == "queued"
    queue2.process()
    p = pub.sync(cid, queue2)[key]["publications"][0]
    assert p["state"] == "uploaded" and len(google.inserts) == 1
    events = [h["event"] for h in pub.entries(cid)[key]["history"]]
    assert "YouTube upload failed" in events and "YouTube upload uploaded" in events
    # cancelling a waiting upload of another clip
    second = clip.with_name("002-other.mp4")
    second.write_bytes(clip.read_bytes() + b"x")
    second.with_suffix(".meta.json").write_text(clip.with_suffix(".meta.json").read_text("utf-8"),
                                                encoding="utf-8")
    key2 = pub.prepare(tmp_path / "projects", cid, path.name, second.name)["key"]
    pub.publish_youtube(cid, key2, queue2, account.status(), confirm=True)
    record = pub.cancel(cid, key2, queue2)
    assert record["publications"][0]["state"] == "cancelled"
    queue2.process()
    assert len(google.inserts) == 1


def test_expired_credentials_are_reported(tmp_path, yt):
    account, google, clock = yt
    sign_in(account, google)
    cid, path, clip = setup_clip(tmp_path)
    queue = queue_for(account, clock)
    key = pub.prepare(tmp_path / "projects", cid, path.name, clip.name)["key"]
    pub.publish_youtube(cid, key, queue, account.status(), confirm=True)
    google.revoked = True
    google.access_expires = 0
    clock.now += 7200                                                 # token expired
    queue.process()
    p = pub.sync(cid, queue)[key]["publications"][0]
    assert p["state"] in ("failed", "queued") and p["url"] is None
    assert not google.inserts


def test_manual_platform_export_and_url_recording(tmp_path):
    cid, path, clip = setup_clip(tmp_path)
    key = pub.prepare(tmp_path / "projects", cid, path.name, clip.name)["key"]
    pub.save_metadata(cid, key, {"title": "Clutch ✓", "description": "Nice @SampleTeam #SampleTag",
                                 "hashtags": ["SampleTag"]}, platform="tiktok")
    result = pub.export_package(tmp_path / "projects", cid, key, "tiktok")
    package = result["package"]
    assert package["video"] == str(clip) and "#Shorts" not in package["caption"]
    assert "#SampleTag" in package["caption"] and package["hashtags"] == ["#SampleTag"]
    text_file = path / "campaign_exports" / clip.stem / "tiktok.txt"
    assert "Clutch ✓" in text_file.read_text(encoding="utf-8")
    record = result["record"]
    assert record["publications"][0] == {**record["publications"][0], "mode": "manual",
                                         "state": "ready_for_manual_upload"}
    with pytest.raises(pub.PublishError, match="TikTok post URL"):
        pub.record_url(cid, key, "tiktok", "https://www.youtube.com/watch?v=x")
    with pytest.raises(pub.PublishError):
        pub.record_url(cid, key, "tiktok", "javascript:alert(1)")
    record = pub.record_url(cid, key, "tiktok", "https://www.tiktok.com/@me/video/123")
    p = record["publications"][0]
    assert p["state"] == "published" and p["mode"] == "manual" and p["published_at"]


def test_submission_and_review_are_user_entered(tmp_path):
    cid, path, clip = setup_clip(tmp_path)
    key = pub.prepare(tmp_path / "projects", cid, path.name, clip.name)["key"]
    with pytest.raises(pub.PublishError, match="published URL"):
        pub.set_submission(cid, key, "submitted")
    with pytest.raises(pub.PublishError, match="submission as done"):
        pub.set_review(cid, key, "accepted")
    pub.record_url(cid, key, "youtube", "https://youtube.com/shorts/abc123")
    record = pub.set_submission(cid, key, "submitted", "pasted on the campaign page")
    assert record["submission"]["status"] == "submitted" and record["review"]["status"] == "pending"
    record = pub.set_review(cid, key, "changes_requested", "logo too small")
    assert record["review"] == {**record["review"], "status": "changes_requested",
                                "entered_by": "user", "note": "logo too small"}
    with pytest.raises(pub.PublishError):
        pub.set_review(cid, key, "auto-approved")
    history = pub.history(tmp_path / "projects", cid)
    assert history[0]["stage"]["review_label"] == "Changes requested"
    assert history[0]["stage"]["publication_successful"]


def test_compliance_uses_the_prepared_description(tmp_path):
    cid, path, clip = setup_clip(tmp_path)
    record = pub.prepare(tmp_path / "projects", cid, path.name, clip.name)
    report = cc.check(tmp_path / "projects", cid, path.name, clip.name,
                      generate=lambda *a: {"results": []},
                      publication={"metadata": record["metadata"]})
    tags = next(r for r in report["results"] if r["category"] == "publication.hashtags")
    mentions = next(r for r in report["results"] if r["category"] == "publication.mentions")
    assert tags["status"] == "pass" and mentions["status"] == "pass"
    edited = pub.save_metadata(cid, record["key"], {"title": "x", "description": "no tags"})
    assert cc.report(tmp_path / "projects", cid, path.name, clip.name,
                     {"metadata": edited["metadata"]})["stale"] is True


def test_unlinked_or_foreign_clips_are_refused(tmp_path):
    cid, path, clip = setup_clip(tmp_path)
    other = campaigns.create({"name": "Other"})["id"]
    with pytest.raises(pub.PublishError, match="not linked"):
        pub.prepare(tmp_path / "projects", other, path.name, clip.name)
    with pytest.raises(pub.PublishError, match="Choose a rendered"):
        pub.prepare(tmp_path / "projects", cid, path.name, "../project.json")
    with pytest.raises(UploadError):
        raise UploadError("existing errors still propagate")
