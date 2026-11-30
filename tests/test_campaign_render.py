"""Phase 13: campaign editing and branding (real FFmpeg renders, generated media)."""
import hashlib
import io
import json
import subprocess

import cv2
import numpy as np
import pytest

import campaign_context
import campaign_render
import campaign_requirements as cr
import campaigns
import projects
import render_clips
from test_campaign_requirements import FakeAI

BRIEF = """Export vertical 9:16 video.
The logo must be in the top-left corner of the video.
The logo must stay visible for the first 5 seconds.
Show #SampleTag on screen in the video.
Mention @SampleTeam in the caption.
Clips must be no longer than 45 seconds.
"""
LOGO_COLOR = (40, 200, 255)          # BGR, opaque part of the test logo


def logo_png(width=200, height=100):
    """RGBA PNG: transparent background, opaque colored rectangle in the middle."""
    img = np.zeros((height, width, 4), dtype=np.uint8)
    img[height // 4: 3 * height // 4, width // 4: 3 * width // 4] = (*LOGO_COLOR, 255)
    ok, data = cv2.imencode(".png", img)
    assert ok
    return data.tobytes()


def make_video(path, seconds=12, size="640x360"):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                    f"testsrc2=size={size}:rate=25:duration={seconds}", "-f", "lavfi", "-i",
                    f"sine=frequency=330:duration={seconds}", "-shortest", "-c:v", "libx264",
                    "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
                   check=True)
    return path


def probe(path):
    out = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,width,height:format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, check=True).stdout)
    video = next(s for s in out["streams"] if s["codec_type"] == "video")
    return {"width": video["width"], "height": video["height"],
            "duration": float(out["format"]["duration"]),
            "audio": any(s["codec_type"] == "audio" for s in out["streams"])}


def frame(path, t):
    data = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(path),
                           "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"],
                          capture_output=True, check=True).stdout
    return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)


def logo_visible(img, box):
    """Mean colour error inside the opaque middle of the logo box."""
    x, y, w, h = box["x"], box["y"], box["w"], box["h"]
    inner = img[y + h // 4 + 3: y + 3 * h // 4 - 3, x + w // 4 + 3: x + 3 * w // 4 - 3]
    return float(np.abs(inner.astype(int) - np.array(LOGO_COLOR)).mean()) < 30


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def campaign_with_logo(brief=BRIEF, approve=True):
    c = campaigns.create({"name": "Brand campaign", "brief": brief, "platforms": ["youtube"]})
    data = logo_png()
    campaigns.add_asset(c["id"], "logo.png", io.BytesIO(data), len(data), role="logo")
    doc = cr.analyze(c["id"], generate=FakeAI())
    if approve:
        cr.approve(c["id"], doc["revision"])
    return c["id"]


def render_project(tmp_path, campaign_id, words=None, segments=None):
    video = make_video(tmp_path / "source.mp4")
    state = projects.create_project(tmp_path / "projects", str(video),
                                    {"clip_mode": "story", "loudnorm": False, "min_len": 1})
    path = projects.project_path(tmp_path / "projects", state["id"])
    projects.atomic_json(path / "transcript.json", {
        "video": str(video), "duration": 12.0,
        "words": words or [{"word": w, "start": 1 + i * 0.5, "end": 1.4 + i * 0.5}
                           for i, w in enumerate("this clutch round was unreal".split())]})
    projects.atomic_json(path / "segments.json", segments or [
        {"start": 1.0, "end": 9.0, "hook": "Clutch round", "overall": 8.0,
         "campaign": {"campaign_id": campaign_id, "relevance": 9, "matched": [], "unmet": []}}])
    if campaign_id:
        projects.set_campaign(path, campaign_id)
    return path, video


# ------------------------------------------------------------- settings

def test_settings_are_derived_from_the_requirements():
    cid = campaign_with_logo()
    info = campaign_render.load(cid)
    s = info["settings"]
    assert s["aspect"] == "9:16" and s["resolution"] is None
    assert s["logo"]["enabled"] and s["logo"]["position"] == "top-left"
    assert s["logo"]["timing"] == "start" and s["logo"]["seconds"] == 5
    assert s["text"]["hashtags_in"] == "video" and s["text"]["mentions_in"] == "description"
    assert s["text"]["banner"] == "#SampleTag"                    # only what goes on screen
    assert "aspect" in info["sources"] and "logo.position" in info["sources"]
    assert info["required_text"] == ["@SampleTeam", "#SampleTag"]
    assert not info["saved"]


def test_unspecified_settings_keep_defaults_and_missing_logo_is_reported():
    c = campaigns.create({"name": "Plain", "brief": "The logo must be shown in every clip.\n"})
    cr.approve(c["id"], cr.analyze(c["id"], generate=FakeAI())["revision"])
    info = campaign_render.load(c["id"])
    assert info["settings"]["aspect"] == "9:16"                   # Chopify default
    assert info["settings"]["logo"]["enabled"] is False
    assert any("no logo file" in n for n in info["notes"])
    assert campaign_render.render_plan(c["id"])["logo"] is None


@pytest.mark.parametrize("bad, message", [
    ({"aspect": "4:3"}, "Aspect"),
    ({"resolution": "1080x1080"}, "not a 9:16"),
    ({"resolution": "1081x1921"}, "even"),
    ({"logo": {"position": "middle"}}, "position"),
    ({"logo": {"width_pct": 90}}, "Logo width"),
    ({"text": {"banner": "x" * 201}}, "too long"),
    ({"text": {"banner": "bad\x07"}}, "control"),
    ({"text": {"hashtags_in": "sky"}}, "description or video"),
])
def test_invalid_settings_are_refused(bad, message):
    with pytest.raises(campaign_render.RenderSettingsError, match=message):
        campaign_render.validate(bad)


def test_save_is_revision_protected_and_reset_keeps_a_copy():
    cid = campaign_with_logo()
    info = campaign_render.load(cid)
    saved = campaign_render.save(cid, {**info["settings"], "aspect": "1:1"}, 0)
    assert saved["saved"] and saved["revision"] == 1 and saved["settings"]["aspect"] == "1:1"
    with pytest.raises(campaigns.Conflict):
        campaign_render.save(cid, info["settings"], 0)
    back = campaign_render.reset(cid)
    assert not back["saved"] and back["settings"]["aspect"] == "9:16"
    assert list((campaigns.root() / cid / "production").glob("render-*.old.json"))


def test_logo_geometry_keeps_aspect_ratio_and_stays_inside():
    for pos in render_clips.LOGO_POSITIONS:
        w, h, x, y = render_clips.logo_box(1080, 1920, 400, 200, pos, 18, 4)
        assert abs(w / h - 2.0) < 0.02 and 0 <= x <= 1080 - w and 0 <= y <= 1920 - h
    w, h, x, y = render_clips.logo_box(1080, 1920, 100, 2000, "top-right", 40, 4)
    assert h <= 1920 * 0.3 + 1 and abs(w / h - 0.05) < 0.01         # tall logo limited
    w, h, x, y = render_clips.logo_box(1080, 1920, 400, 200, "top-left", 18, 4)
    assert y >= round(1920 * render_clips.SAFE_AREAS["9:16"]["top"] * 0.5)  # under the top bar


# ---------------------------------------------------------- real renders

def test_campaign_render_with_logo_text_and_requirements(tmp_path):
    cid = campaign_with_logo()
    info = campaign_render.load(cid)
    settings = {**info["settings"], "text": {**info["settings"]["text"],
                "banner": "@Team #Tag ✓ é {x} \\ end", "intro_text": "Watch this",
                "intro_seconds": 2}}
    campaign_render.save(cid, settings, 0)
    path, video = render_project(tmp_path, cid)
    before = sha(video)
    state = projects.run_project(path, action="render")
    assert state["status"] == "complete", state.get("error")
    clip = next(p for p in (path / "clips").glob("*.mp4"))
    media = probe(clip)
    assert (media["width"], media["height"]) == (1080, 1920) and media["audio"]
    assert abs(media["duration"] - 8.0) < 0.5
    meta = json.loads(clip.with_suffix(".meta.json").read_text(encoding="utf-8"))
    assert meta["campaign"]["campaign_id"] == cid and meta["campaign"]["settings"]["aspect"] == "9:16"
    box = meta["render"]["logo"]
    assert box["position"] == "top-left" and box["window"] == [0.0, 5.0]
    assert abs(box["w"] / box["h"] - 2.0) < 0.05                     # not stretched
    assert logo_visible(frame(clip, 2.0), box)                       # logo in the first 5 s
    assert not logo_visible(frame(clip, 7.0), box)                   # ...and gone after
    kinds = {o["kind"]: o for o in meta["render"]["overlays"]}
    assert kinds["banner"]["text"] == "@Team #Tag ✓ é {x} \\ end"
    assert kinds["intro"]["end"] == 2.0
    srt = clip.with_suffix(".srt").read_text(encoding="utf-8")
    assert "clutch" in srt.lower()
    assert sha(video) == before                                      # source untouched
    assert not list((path / "clips").glob("_*"))                     # no partial files


def test_rerender_after_a_settings_change_keeps_the_old_clip(tmp_path):
    cid = campaign_with_logo()
    path, _ = render_project(tmp_path, cid)
    projects.run_project(path, action="render")
    first = next((path / "clips").glob("*.mp4"))
    first_hash = sha(first)
    info = campaign_render.load(cid)
    campaign_render.save(cid, {**info["settings"], "resolution": "720x1280",
                               "logo": {**info["settings"]["logo"], "timing": "whole",
                                        "position": "bottom-right"}}, 0)
    projects.run_project(path, action="render")
    clips = sorted((path / "clips").glob("*.mp4"))
    assert len(clips) == 2 and sha(first) == first_hash             # old clip unchanged
    new = next(c for c in clips if c != first)
    media = probe(new)
    assert (media["width"], media["height"]) == (720, 1280)
    box = json.loads(new.with_suffix(".meta.json").read_text(encoding="utf-8"))["render"]["logo"]
    assert box["window"] is None and box["x"] + box["w"] <= 720 and box["y"] + box["h"] <= 1280
    assert box["y"] > 640 and logo_visible(frame(new, 7.0), box)     # bottom, whole clip


def test_hinglish_and_unicode_captions(tmp_path):
    cid = campaign_with_logo()
    words = [{"word": "यह", "start": 1.0, "end": 1.4}, {"word": "clutch", "start": 1.5, "end": 1.9},
             {"word": "ज़बरदस्त", "start": 2.0, "end": 2.5}, {"word": "café", "start": 2.6, "end": 3.0}]
    seg = {"start": 1.0, "end": 9.0, "hook": "Clutch round", "overall": 8.0}
    video = make_video(tmp_path / "src.mp4")
    out = render_clips.render(seg, words, video, 640, 360, tmp_path, "9:16",
                              out_dir=tmp_path / "out", loudnorm=False,
                              overlays=[{"text": "क्लच ✓ é", "kind": "banner", "start": 0,
                                         "end": None, "position": "top"}])
    srt = out.with_suffix(".srt").read_text(encoding="utf-8")
    assert "clutch" in srt and "café" in srt
    assert not any("ऀ" <= ch <= "ॿ" for ch in srt)        # Roman script captions
    assert probe(out)["height"] == 1920


def test_missing_or_invalid_logo_fails_clearly_without_partial_files(tmp_path):
    cid = campaign_with_logo()
    path, _ = render_project(tmp_path, cid)
    logo_id = campaigns.load(cid)["logo"]
    asset, _ = campaigns.asset_path(cid, logo_id)
    asset.write_bytes(b"\x89PNG\r\n\x1a\n" + b"broken")             # corrupt the stored copy
    with pytest.raises(ValueError, match="logo"):
        projects.run_project(path, action="render")
    asset.unlink()
    with pytest.raises(ValueError, match="logo"):
        campaign_render.render_plan(cid)
    assert not list((path / "clips").glob("*.mp4")) if (path / "clips").exists() else True


@pytest.mark.parametrize("failure", [subprocess.CalledProcessError(1, "ffmpeg"),
                                     KeyboardInterrupt()])
def test_ffmpeg_failure_and_cancellation_leave_no_partial_clip(tmp_path, monkeypatch, failure):
    video = make_video(tmp_path / "src.mp4", seconds=6)
    real_run = subprocess.run

    def run(cmd, *a, **k):
        if isinstance(cmd, list) and cmd[:1] == ["ffmpeg"] and "-filter_complex" in cmd:
            out = cmd[-1]
            (tmp_path / "out" / out).write_bytes(b"half")            # a half-written file
            raise failure
        return real_run(cmd, *a, **k)
    monkeypatch.setattr(render_clips.subprocess, "run", run)
    with pytest.raises(type(failure)):
        render_clips.render({"start": 0.5, "end": 4.0, "hook": "x"}, [], video, 640, 360,
                            tmp_path, "9:16", out_dir=tmp_path / "out", loudnorm=False)
    assert list((tmp_path / "out").glob("*.mp4")) == []
    assert video.is_file()


def test_unlinked_projects_render_exactly_as_before(tmp_path):
    path, _ = render_project(tmp_path, None, segments=[
        {"start": 1.0, "end": 9.0, "hook": "Normal clip", "overall": 8.0}])
    state = projects.run_project(path, action="render")
    clip = next((path / "clips").glob("*.mp4"))
    meta = json.loads(clip.with_suffix(".meta.json").read_text(encoding="utf-8"))
    assert "campaign" not in meta and "logo" not in meta["render"]
    expected = render_clips.ASPECTS[state["options"]["aspect"]][:2]     # the project's own aspect
    assert (probe(clip)["width"], probe(clip)["height"]) == expected
    assert state["status"] == "complete"
    assert campaign_context  # module imported for the campaign path
