"""Share & Export: one place to prepare a rendered clip for YouTube,
Instagram, TikTok and X.

YouTube reuses the existing approval-gated upload queue (a draft, never an
upload). Instagram, TikTok and X get ready-to-upload packages that are never
reported as published. No network, no AI, no real uploads.
"""
import json
import threading
import urllib.error
import urllib.request

import pytest

import dashboard
import projects
import share
import storage

URL = "https://youtu.be/CukYTtF72KY"


@pytest.fixture
def studio(tmp_path):
    httpd = dashboard.make_server(tmp_path / "projects", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    httpd.base = f"http://127.0.0.1:{httpd.server_port}"
    yield httpd
    httpd.shutdown()


def make_clip(app, name="001-ab12-bank-heist.mp4", seconds=95.1, size=4096, payload=b"a"):
    state = projects.create_project(app.root, URL, {"min_len": 15})
    path = projects.project_path(app.root, state["id"])
    (path / "clips").mkdir(exist_ok=True)
    clip = path / "clips" / name
    clip.write_bytes(payload * size)
    clip.with_suffix(".png").write_bytes(b"\x89PNG fake poster")
    clip.with_suffix(".meta.json").write_text(json.dumps({
        "title": "Bank heist gone wrong #shorts", "start": 10.0, "end": 10.0 + seconds,
        "render": {"verified": {"ok": True, "duration": seconds, "width": 1080,
                                "height": 1920}}}), encoding="utf-8")
    projects.atomic_json(path / "transcript.json", {
        "video": str(clip), "duration": 600, "language": "en",
        "words": [{"word": w, "start": 10.0 + i, "end": 10.5 + i}
                  for i, w in enumerate("the police chased us across the city.".split())]})
    return state["id"], path, clip


def call(studio, path, data=None):
    request = urllib.request.Request(studio.base + path)
    if data is not None:
        request.data = json.dumps(data).encode()
        request.add_header("Content-Type", "application/json")
        request.add_header("X-Chopify-Token", studio.app.token)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read()
            return response.status, (json.loads(body) if body[:1] in (b"{", b"[") else body)
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


TEXT = {"title": "Bank heist gone wrong", "caption": "The police chased us across the city.",
        "hashtags": ["gta", "heist"]}


# ------------------------------------------------------------ destinations

@pytest.mark.parametrize("platform", ["instagram", "tiktok", "x"])
def test_one_manual_destination_prepares_only_its_own_package(studio, platform):
    app = studio.app
    pid, path, clip = make_clip(app)
    result = app.share_prepare(pid, clip.name, [platform], TEXT)
    assert list(result["results"]) == [platform]
    record = result["results"][platform]
    assert record["status"] == "ready" and record["label"] == "Ready to upload"
    assert record["mode"] == "manual"
    folder = path / "share" / clip.stem / platform
    assert record["folder"] == str(folder)
    caption = folder / ("post.txt" if platform == "x" else "caption.txt")
    assert caption.is_file() and "#gta #heist" in caption.read_text(encoding="utf-8")
    meta = json.loads((folder / "post.json").read_text(encoding="utf-8"))
    assert meta["published"] is False and meta["publishing"] == "manual"
    assert meta["video"] == str(clip), "the rendered clip is reused, not copied or re-rendered"
    assert (meta["width"], meta["height"], meta["aspect"]) == (1080, 1920, "9:16")
    assert (folder / "cover.png").read_bytes() == clip.with_suffix(".png").read_bytes()
    assert str(clip) in (folder / "README.txt").read_text(encoding="utf-8")
    assert not list(folder.glob("*.mp4")), "no duplicate video file"
    others = [p for p in share.MANUAL if p != platform]
    assert not any((path / "share" / clip.stem / p).exists() for p in others)
    assert app.uploads.entries() == [], "a manual package never touches the YouTube queue"


def test_youtube_destination_reuses_the_upload_queue_and_never_uploads(studio):
    app = studio.app
    pid, path, clip = make_clip(app)
    kicked = []
    app.kick_uploads = lambda: kicked.append(True)
    result = app.share_prepare(pid, clip.name, ["youtube"], None)
    yt = result["results"]["youtube"]
    assert yt["status"] == "ready" and yt["upload_state"] == "draft"
    [entry] = app.uploads.entries()
    assert entry["state"] == "draft" and entry["approved_at"] is None
    assert entry["file"] == str(clip.resolve()) and not kicked
    assert not (path / "share" / clip.stem).exists(), "YouTube uses the queue, not a package"
    # preparing again reuses the same draft: one upload mechanism, one entry
    app.share_prepare(pid, clip.name, ["youtube"], None)
    assert len(app.uploads.entries()) == 1


def test_edited_text_goes_into_the_youtube_draft(studio):
    app = studio.app
    pid, _, clip = make_clip(app)
    app.share_prepare(pid, clip.name, ["youtube"], TEXT)
    meta = app.uploads.entries()[0]["metadata"]
    assert meta["title"] == "Bank heist gone wrong"
    assert "The police chased us" in meta["description"]
    assert {"gta", "heist"} <= {h.lower() for h in meta["hashtags"]}


@pytest.mark.parametrize("platforms", [
    ["youtube", "instagram"], ["instagram", "tiktok", "x"],
    ["youtube", "instagram", "tiktok", "x"]])
def test_multiple_destinations_are_prepared_independently(studio, platforms):
    app = studio.app
    pid, path, clip = make_clip(app)
    result = app.share_prepare(pid, clip.name, platforms, TEXT)
    assert list(result["results"]) == platforms
    assert all(r["status"] == "ready" for r in result["results"].values())
    manual = [p for p in platforms if p != "youtube"]
    assert sorted(d.name for d in (path / "share" / clip.stem).iterdir()) == sorted(manual)
    assert len(app.uploads.entries()) == ("youtube" in platforms)


def test_platform_text_rules_only_apply_to_their_own_platform(studio):
    app = studio.app
    pid, path, clip = make_clip(app, seconds=1250)         # longer than X's 20 min
    long_title = "A very long title about the bank heist " * 7  # ~280 chars
    text = {**TEXT, "title": long_title.strip()}
    result = app.share_prepare(pid, clip.name, ["instagram", "tiktok", "x"], text)
    x = result["results"]["x"]
    assert x["status"] == "needs_attention" and x["label"] == "Needs attention"
    assert any("280" in w for w in x["warnings"]) and any("1200 s" in w for w in x["warnings"])
    # a 150 s clip is fine on X: 2 min 20 s is the Direct Message limit, not posts
    _, _, short = make_clip(app, name="002-cd34-short.mp4", seconds=150, payload=b"s")
    assert share.checks("x", TEXT, share._clip_details(short)) == []
    assert result["results"]["instagram"]["status"] == "ready"
    assert result["results"]["tiktok"]["status"] == "ready"
    posted = (path / "share" / clip.stem / "x" / "post.txt").read_text(encoding="utf-8")
    assert long_title.strip() in posted, "Chopify warns; it never cuts the text itself"
    many = {**TEXT, "hashtags": [f"tag{i}" for i in range(31)]}
    result = app.share_prepare(pid, clip.name, ["instagram", "tiktok"], many)
    assert result["results"]["instagram"]["status"] == "needs_attention"
    assert result["results"]["tiktok"]["status"] == "ready", "30-hashtag rule is Instagram's"


def test_x_counts_characters_the_way_x_does():
    assert share.x_length("a" * 280) == 280
    assert share.x_length("see https://example.com/a/very/long/path") == 4 + 23
    assert share.x_length("😀") == 2 and share.x_length("é") == 1


def test_one_failing_destination_keeps_the_others(studio, monkeypatch):
    app = studio.app
    pid, path, clip = make_clip(app)
    real = share.package

    def flaky(path_, clip_, platform, text):
        if platform == "tiktok":
            raise OSError("disk full")
        return real(path_, clip_, platform, text)
    monkeypatch.setattr(share, "package", flaky)
    result = app.share_prepare(pid, clip.name, ["youtube", "instagram", "tiktok", "x"], TEXT)
    statuses = {p: r["status"] for p, r in result["results"].items()}
    assert statuses == {"youtube": "ready", "instagram": "ready", "tiktok": "failed",
                        "x": "ready"}
    assert result["results"]["tiktok"]["error"] == "disk full"
    overview = app.share_project(pid)["clips"][0]["destinations"]
    assert overview["tiktok"]["status"] == "failed" and overview["x"]["status"] == "ready"
    # a later failure never hides a package that still exists
    monkeypatch.setattr(share, "package", lambda *a: (_ for _ in ()).throw(OSError("x")))
    app.share_prepare(pid, clip.name, ["instagram"], TEXT)
    assert app.share_project(pid)["clips"][0]["destinations"]["instagram"]["status"] == "ready"


# ------------------------------------------------------------------ status

def test_published_only_when_youtube_confirms_an_upload(studio):
    app = studio.app
    pid, path, clip = make_clip(app)
    app.share_prepare(pid, clip.name, ["youtube", "instagram", "tiktok", "x"], TEXT)
    entry = app.uploads.entries()[0]

    def destinations(state, url=None, **more):
        app.uploads._save([{**entry, "state": state, "url": url, **more}])
        return app.share_project(pid)["clips"][0]["destinations"]
    assert destinations("draft")["youtube"]["label"] == "Ready to upload"
    assert destinations("queued")["youtube"]["label"] == "Queued", "nothing is being sent"
    assert destinations("uploading")["youtube"]["status"] == "preparing"
    assert destinations("uploading", session="s")["youtube"]["status"] == "uploading"
    old = destinations("uploading", session="s", last_progress_at=1.0)["youtube"]
    assert old["status"] == "stalled", "no progress never looks active"
    assert destinations("failed")["youtube"]["status"] == "failed"
    assert destinations("failed", next_attempt=9e9)["youtube"]["label"] == "Retry scheduled"
    assert destinations("quota_wait")["youtube"]["status"] == "rate_limited"
    assert destinations("needs_attention")["youtube"]["status"] == "needs_attention"
    url = "https://youtube.com/shorts/v1"
    assert destinations("uploaded", url)["youtube"]["label"] == "Processing on YouTube"
    done = destinations("uploaded", url, youtube_status="processed", privacy_status="private")
    assert done["youtube"]["label"] == "On YouTube (private)"
    done = destinations("uploaded", url, youtube_status="processed", privacy_status="public")
    assert done["youtube"]["label"] == "Published"
    assert done["youtube"]["status"] == "published"
    assert done["youtube"]["url"] == "https://youtube.com/shorts/v1"
    assert destinations("cancelled")["youtube"]["status"] == "not_prepared"
    for platform in share.MANUAL:
        assert done[platform]["status"] == "ready", "a package is never 'published'"
    labels = {item["label"] for item in share.history(app.root, app.uploads)}
    assert "Published" not in {i["label"] for i in share.history(app.root, app.uploads)
                               if i["platform"] != "youtube"} and labels


def test_removed_package_reads_not_prepared(studio):
    app = studio.app
    pid, path, clip = make_clip(app)
    app.share_prepare(pid, clip.name, ["instagram"], TEXT)
    import shutil
    shutil.rmtree(path / "share" / clip.stem)
    status = app.share_project(pid)["clips"][0]["destinations"]["instagram"]
    assert status["status"] == "not_prepared" and "prepare it again" in status["note"]


def test_share_history_lists_uploads_and_packages(studio):
    app = studio.app
    pid, path, clip = make_clip(app)
    app.share_prepare(pid, clip.name, ["youtube", "tiktok"], TEXT)
    items = app.share_overview()["history"]
    assert {(i["platform"], i["status"]) for i in items} == {("youtube", "ready"),
                                                             ("tiktok", "ready")}
    assert all(i["clip"] == clip.name and i["project_title"] for i in items)


def test_share_records_survive_storage_cleanup_but_packages_are_regenerable():
    assert storage.classify("share/share.json") == "kept_metadata"
    assert storage.protected("share/share.json")
    assert storage.classify("share/001-x/instagram/caption.txt") == "temporary"
    assert storage.classify("clips/001-x.mp4") == "final_clips"


def test_previews_and_missing_clips_cannot_be_shared(studio):
    app = studio.app
    pid, path, clip = make_clip(app)
    (path / "previews").mkdir()
    (path / "previews" / "p.mp4").write_bytes(b"x")
    for name in ("../previews/p.mp4", "missing.mp4", "001-ab12-bank-heist.srt"):
        with pytest.raises(ValueError):
            app.share_prepare(pid, name, ["instagram"], TEXT)
    with pytest.raises(ValueError, match="Unknown destination"):
        app.share_prepare(pid, clip.name, ["facebook"], TEXT)
    with pytest.raises(ValueError, match="at least one"):
        app.share_prepare(pid, clip.name, [], TEXT)


def test_devanagari_post_text_is_refused_by_the_output_policy(studio):
    app = studio.app
    pid, _, clip = make_clip(app)
    with pytest.raises(ValueError, match="Roman letters"):
        app.share_prepare(pid, clip.name, ["instagram"], {**TEXT, "title": "नमस्ते दोस्तों"})


# ------------------------------------------------------------------- HTTP

def test_share_routes_over_http(studio, monkeypatch):
    app = studio.app
    pid, path, clip = make_clip(app)
    status, data = call(studio, "/api/share")
    assert status == 200 and set(data["platforms"]) == {"youtube", "instagram", "tiktok", "x"}
    assert data["platforms"]["youtube"]["mode"] == "api"
    assert all(data["platforms"][p]["mode"] == "manual" for p in ("instagram", "tiktok", "x"))
    assert [p["clips"] for p in data["projects"] if p["id"] == pid] == [1]
    status, text = call(studio, f"/api/projects/{pid}/share-text?clip={clip.name}")
    assert status == 200 and text["source"] == "rules" and text["title"]
    assert "shorts" not in [h.lower() for h in text["hashtags"]]
    status, result = call(studio, f"/api/projects/{pid}/share",
                          {"clip": clip.name, "platforms": ["instagram", "x"], "text": TEXT})
    assert status == 200 and result["results"]["instagram"]["status"] == "ready"
    status, body = call(studio, f"/media/{pid}/share/{clip.stem}/instagram/caption.txt")
    assert status == 200 and b"Bank heist gone wrong" in body
    status, err = call(studio, f"/media/{pid}/share/{clip.stem}/instagram/..%2F..%2Fproject.json")
    assert status in (400, 404)
    status, err = call(studio, f"/api/projects/{pid}/share",
                       {"clip": clip.name, "platforms": ["facebook"]})
    assert status == 400 and "Unknown destination" in err["error"]
    opened = []
    monkeypatch.setattr(dashboard.os, "startfile", opened.append, raising=False)
    monkeypatch.setattr(dashboard.sys, "platform", "win32")
    status, data = call(studio, f"/api/projects/{pid}/share-folder",
                        {"clip": clip.name, "platform": "x"})
    assert status == 200 and opened == [str(path / "share" / clip.stem / "x")]
    status, err = call(studio, f"/api/projects/{pid}/share-folder",
                       {"clip": clip.name, "platform": "tiktok"})
    assert status == 400 and "Prepare this package first" in err["error"]


def test_post_without_token_is_rejected(studio):
    pid, _, clip = make_clip(studio.app)
    request = urllib.request.Request(studio.base + f"/api/projects/{pid}/share",
                                     data=json.dumps({"clip": clip.name,
                                                      "platforms": ["x"]}).encode(),
                                     headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as caught:
        urllib.request.urlopen(request, timeout=10)
    assert caught.value.code == 403
