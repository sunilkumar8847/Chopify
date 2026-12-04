"""Long-form gaming clips (75-120 s stories) and the streamer/gameplay layout.

Which tests prove what:
* Story tests: pure logic on generated transcripts (no AI calls).
* Tracking / crop tests: REAL video. Generated clips with a known moving
  subject are decoded by ffmpeg and analysed by gamelayout; the detector is a
  real pixel detector (colour blobs via OpenCV), not mocked detections. They
  validate the tracker, crop path and fallbacks - not NanoDet's accuracy.
* Render tests: REAL ffmpeg renders of generated videos, checked by decoding
  the output (panel colours, subject visibility, audio/video sync, captions).
* NanoDet + YuNet on real gameplay: test_real_gta_source_* (local only; skipped
  when the GTA project is not on this machine).
"""
import json
import math
import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest

import gamelayout
import projects
import render_clips
import story
import visual_check

FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg is required")
GTA = Path(__file__).resolve().parents[1] / "projects" / "5771f27a0355" / "source.mp4"


# ------------------------------------------------------------ helpers

def talk(seconds, step=3.3):
    """Words forming one 4-word sentence every ``step`` seconds."""
    words, t = [], 0.0
    while t < seconds:
        for j, w in enumerate(("we", "go", "fast", "now.")):
            words.append({"word": w, "start": round(t + 0.7 * j, 2),
                          "end": round(t + 0.7 * j + 0.6, 2)})
        t += step
    return words


def proposal(first, last, **extra):
    base = {"first": first, "last": last, "title": "Chase", "type": "story",
            "hook_line": "go", "why": "a chase", "hook_score": 7, "context_score": 6,
            "middle_score": 8, "payoff_score": 7, "coherence_score": 8,
            "engagement_score": 7, "chunk": [0, 400]}
    base.update(extra)
    return base


def build(p, seconds=1200, min_len=75, max_len=120, words=None):
    words = words or talk(seconds)
    sents = story.sentences(words)
    return story.build_checked(p, sents, story.clean_words(words), [], min_len, max_len)


class ColorDetector:
    """Real pixel detector for generated videos: red blobs are "car",
    blue blobs are "person". Used instead of NanoDet on synthetic frames."""
    name = "color-blob-test-detector"

    def detect(self, frame):
        import cv2
        out = []
        h, w = frame.shape[:2]
        b, g, r = frame[..., 0].astype(int), frame[..., 1].astype(int), frame[..., 2].astype(int)
        for cls, mask in (("car", (r > 170) & (g < 80) & (b < 80)),
                          ("person", (b > 170) & (g < 80) & (r < 80))):
            n, _, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), 8)
            for i in range(1, n):
                x, y, bw, bh, area = stats[i]
                if area >= 30:
                    out.append({"cls": cls, "conf": 0.9,
                                "box": (x / w, y / h, (x + bw) / w, (y + bh) / h)})
        return out


NO_FACES = ("none", None)


@pytest.fixture(autouse=True)
def no_face_model(monkeypatch, request):
    """Generated videos contain no faces; skip loading the face model."""
    if "real_gta" in request.node.name:
        return
    monkeypatch.setattr(gamelayout, "faces_in", lambda kind, det, frame: [])
    monkeypatch.setattr(gamelayout, "face_detector", lambda: NO_FACES)


def make_video(path, seconds=8.0, fps=30, size=(640, 360), car=None, person=None,
               cam=True, flash=None, beep=None, cut_at=None):
    """Generated gameplay: textured background, optional red "car" and blue
    "person" at car(t)/person(t) -> (cx, cy) or None, a green bordered webcam
    at the bottom left, a white flash at ``flash`` s and a 1 kHz beep at
    ``beep`` s."""
    w, h = size
    rng = np.random.default_rng(1)
    texture = rng.integers(40, 120, (h, w, 3), dtype=np.uint8)
    texture[..., 2] //= 2                       # keep red low in the background
    texture[..., 0] //= 2                       # and blue
    other = np.roll(texture, w // 3, axis=1)[..., ::-1].copy()
    other[..., 0] //= 2
    other[..., 2] //= 2
    frames = int(seconds * fps)
    raw = path.with_suffix(".rgb")
    with open(raw, "wb") as f:
        for i in range(frames):
            t = i / fps
            img = (other if cut_at is not None and t >= cut_at else texture).copy()
            # the person walks in front of the car (drawn on top, shorter than
            # it, so the car stays one blob) and disappears when getting in
            for fn, color, (bw, bh) in ((car, (0, 0, 230), (64, 32)),
                                        (person, (230, 0, 0), (26, 24))):
                pos = fn(t) if fn else None
                if pos:
                    x, y = int(pos[0] * w), int(pos[1] * h)
                    img[max(0, y - bh // 2):y + bh // 2, max(0, x - bw // 2):x + bw // 2] = color
            if cam:
                img[int(h * 0.62):h, 0:int(w * 0.25)] = (0, 200, 0)
                img[int(h * 0.62):int(h * 0.62) + 4, 0:int(w * 0.25)] = (255, 255, 255)
                img[int(h * 0.62):h, int(w * 0.25) - 4:int(w * 0.25)] = (255, 255, 255)
            if flash is not None and flash <= t < flash + 3 / fps:
                img[:] = 255
            f.write(img.tobytes())
    audio = path.with_suffix(".wav")
    rate = 48000
    samples = np.zeros(int(seconds * rate), np.int16)
    if beep is not None:
        k = int(beep * rate)
        tt = np.arange(int(0.1 * rate)) / rate
        samples[k:k + len(tt)] = (12000 * np.sin(2 * math.pi * 1000 * tt)).astype(np.int16)
    with wave.open(str(audio), "wb") as wv:
        wv.setnchannels(1)
        wv.setsampwidth(2)
        wv.setframerate(rate)
        wv.writeframes(samples.tobytes())
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
                    "-s", f"{w}x{h}", "-r", str(fps), "-i", str(raw), "-i", str(audio),
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12", "-g", "15",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)], check=True)
    raw.unlink()
    audio.unlink()
    return path


def analyse(path, seconds, framing="track", manual_cam=None):
    samples = gamelayout.sample(path, 0.0, seconds, detector=ColorDetector(), faces=NO_FACES)
    cam = gamelayout.find_facecam(samples, manual_cam)
    w, h = gamelayout.probe_size(path)
    return samples, gamelayout.plan(samples, seconds, w, h, 1080, 1248, framing, cam)


def centre_at(plan, t):
    path = plan["path"]
    best = min(path, key=lambda p: abs(p[0] - t))
    return best[1]


def kind_at(plan, t):
    return next(k for a, b, k in plan["segments"] if a <= t < b or b == plan["segments"][-1][1])


# ------------------------------------------------------------ duration rules

def test_new_story_projects_default_to_75_120_seconds():
    assert projects.NEW_PROJECT_DEFAULTS["min_len"] == 75
    assert projects.NEW_PROJECT_DEFAULTS["max_len"] == 120
    assert "situation into a 75-120" in story.SYSTEM and "NEVER leave a situation out" in story.SYSTEM
    assert "situation into a 90-120" in story.system_prompt(90, 120)


def test_short_story_grows_only_inside_its_related_range_to_75_seconds():
    c, why = build(proposal(10, 20, related_first=0, related_last=40,
                            beats={"setup": 10, "event": 14, "reaction": 18, "payoff": 20}))
    assert why is None and 75 <= c["duration"] <= 120
    first, last = c["story"]["sentences"]
    assert 0 <= first <= 10 and 20 <= last <= 40
    assert any("same story" in n for n in c["boundaries"]["notes"])
    assert c["story"]["natural_seconds"] < 75


def test_short_story_without_enough_related_context_is_rejected_not_padded():
    c, why = build(proposal(10, 20, related_first=8, related_last=22,
                            beats={"setup": 10, "event": 14, "payoff": 20}))
    assert c is None and why.startswith("too short")
    assert "not padded with unrelated footage" in why and "minimum 75 s" in why
    # no related range at all: the old "add the following sentences" padding is gone
    c, why = build(proposal(10, 15))
    assert c is None and why.startswith("too short")


def test_maximum_120_seconds_never_cuts_setup_or_payoff():
    ok, why = build(proposal(0, 40, related_first=0, related_last=40,
                             beats={"setup": 6, "event": 20, "payoff": 38}))
    assert why is None and ok["duration"] <= 120
    first, last = ok["story"]["sentences"]
    assert first <= 6 and last >= 38, "setup and payoff kept"
    long, why = build(proposal(0, 60, related_first=0, related_last=60,
                               beats={"setup": 2, "event": 30, "payoff": 58}))
    assert long is None and why.startswith("too long")


def test_minimum_is_enforced_for_every_built_clip():
    sents = story.sentences(talk(1200))
    words = story.clean_words(talk(1200))
    for first in range(0, 200, 13):
        c, _ = story.build_checked(proposal(first, first + 8, related_first=max(0, first - 20),
                                            related_last=first + 30), sents, words, [], 75, 120)
        if c:
            assert 75 <= c["duration"] <= 120


def test_start_on_a_continuation_moves_back_and_dangling_end_moves_forward():
    words = talk(600)
    sents = story.sentences(words)
    sents[12]["text"] = "and then we go"          # continues sentence 11
    sents[30]["text"] = "we go to the"             # unfinished
    c, why = story.build_checked(proposal(12, 30, related_first=5, related_last=40,
                                          beats={"event": 20, "payoff": 30}),
                                 sents, story.clean_words(words), [], 60, 120)
    assert why is None, why
    first, last = c["story"]["sentences"]
    assert first < 12 and last > 30
    assert any("continued an earlier one" in n for n in c["boundaries"]["notes"])
    assert any("unfinished" in n for n in c["boundaries"]["notes"])


def test_story_without_a_main_event_or_with_low_completeness_is_rejected():
    c, why = build(proposal(10, 35, beats={"setup": 10, "payoff": 35}))
    assert c is None and "no main event" in why
    c, why = build(proposal(10, 35, coherence_score=2))
    assert c is None and why.startswith("incomplete story")


def test_payoff_beyond_the_given_end_is_included():
    c, why = build(proposal(10, 30, related_first=10, related_last=40,
                            beats={"setup": 10, "event": 20, "payoff": 34}))
    assert why is None and c["story"]["sentences"][1] >= 34
    assert any("payoff" in n for n in c["boundaries"]["notes"])


def test_every_story_up_to_120_seconds_fits_inside_one_part():
    sents = story.sentences(talk(4200))
    parts = story.chunks(sents)
    for a in range(0, len(sents)):
        b = a
        while b + 1 < len(sents) and sents[b + 1]["end"] - sents[a]["start"] <= 120:
            b += 1
        assert any(lo <= a and b <= hi for lo, hi in parts), f"story {a}-{b} split by a border"


def test_cache_key_changes_with_prompt_version_and_length_rule(tmp_path):
    sents = story.sentences(talk(200))
    seen = []

    class Judge:
        label = "fake:judge"

        def chat_json(self, system, prompt, schema=None):
            seen.append(system)
            return {"summary": "a chase", "stories": []}

    story.judge_chunks(tmp_path, Judge(), sents, "t", min_len=75, max_len=120)
    story.judge_chunks(tmp_path, Judge(), sents, "t", min_len=75, max_len=120)
    assert len(seen) == 1, "second run served from the cache"
    story.judge_chunks(tmp_path, Judge(), sents, "t", min_len=90, max_len=120)
    assert len(seen) == 2 and "situation into a 90-120" in seen[-1]


def test_long_rate_limit_stops_calls_and_the_next_run_resumes(tmp_path):
    import llm as llm_mod
    sents = story.sentences(talk(1500))
    calls = []

    class Limited:
        label = "fake:limited"

        def __init__(self, fail_from):
            self.fail_from = fail_from

        def chat_json(self, system, prompt, schema=None):
            calls.append(prompt)
            if len(calls) > self.fail_from:
                raise llm_mod.LLMError("Groq free-plan rate limit: wait about 2034s more")
            return {"summary": "x", "stories": []}

    report = []
    _, warnings = story.judge_chunks(tmp_path, Limited(2), sents, "t", report=report,
                                     sleep=lambda s: None)
    parts = len(report)
    assert parts > 4
    assert len(calls) == 3, "no further calls after a long rate limit"
    assert [r["status"] for r in report].count("failed") == parts - 2
    assert any("rate limit" in w for w in warnings)
    calls.clear()
    report = []
    story.judge_chunks(tmp_path, Limited(99), sents, "t", report=report, sleep=lambda s: None)
    assert len(calls) == parts - 2, "only the unjudged parts are sent again"
    assert sum(r["cached"] for r in report) == 2


def test_campaign_maximum_shorter_than_the_minimum_is_reported_as_a_conflict():
    source = Path(projects.__file__).read_text(encoding="utf-8")
    assert "Clip length conflict" in source


def test_render_refuses_story_clips_shorter_than_the_minimum():
    options = projects.validate_options({"aspect": "9:16", "clip_mode": "story",
                                         "min_len": 75, "max_len": 120})
    assert "minimum is 75s" in projects.length_problem({"start": 0, "end": 30}, options)
    assert projects.length_problem({"start": 0, "end": 80}, options) is None
    auto = projects.validate_options({"aspect": "9:16", "clip_mode": "auto"})
    assert projects.length_problem({"start": 0, "end": 30}, auto) is None


# ------------------------------------------------------------ options

def test_stream_layout_options_validate():
    ok = projects.validate_options({"aspect": "9:16", "layout": "stream", "split_ratio": 0.4,
                                    "facecam": {"x": 0, "y": 0.5, "w": 0.3, "h": 0.5},
                                    "gameplay_framing": "manual", "gameplay_x": 0.6})
    assert ok["facecam"] == {"x": 0.0, "y": 0.5, "w": 0.3, "h": 0.5}
    for bad in ({"layout": "stream", "aspect": "16:9"},
                {"aspect": "9:16", "split_ratio": 0.9},
                {"aspect": "9:16", "facecam": {"x": 0.9, "y": 0, "w": 0.5, "h": 0.5}},
                {"aspect": "9:16", "gameplay_framing": "zoom"},
                {"aspect": "9:16", "gameplay_x": 2}):
        with pytest.raises(ValueError):
            projects.validate_options(bad)
    assert projects.DEFAULT_OPTIONS["split_ratio"] == 0.38


def test_unused_name_never_overwrites(tmp_path):
    first = tmp_path / "001-clip.mp4"
    assert render_clips.unused_name(first) == first
    first.write_bytes(b"x")
    assert render_clips.unused_name(first).name == "001-clip-2.mp4"
    (tmp_path / "001-clip-2.mp4").write_bytes(b"x")
    assert render_clips.unused_name(first).name == "001-clip-3.mp4"
    prev = tmp_path / "a.preview.mp4"
    prev.write_bytes(b"x")
    assert render_clips.unused_name(prev).name == "a-2.preview.mp4"


# ------------------------------------------------------------ facecam (logic)

def test_facecam_is_the_small_face_that_stays_in_a_corner():
    times = [i * 0.2 for i in range(50)]
    faces = [[(0.15, 0.75, 0.08, 0.18, 0.9)] + ([(0.5, 0.4, 0.05, 0.1, 0.8)] if i % 3 else [])
             for i in range(50)]
    objects = [[{"cls": "person", "conf": 0.7, "box": (0.0, 0.55, 0.28, 1.0)}]
               for _ in range(50)]
    cam = gamelayout.find_facecam({"times": times, "faces": faces, "objects": objects})
    assert cam["found"] and cam["method"].startswith("face + person box")
    x, y, w, h = cam["region"]
    assert x == 0.0 and abs(y - 0.55) < 0.06 and abs(x + w - 0.28) < 0.05 and y + h == 1.0
    assert cam["confidence"] > 0.8


def test_facecam_not_found_for_moving_or_central_faces():
    times = [i * 0.2 for i in range(40)]
    moving = [[(0.1 + i * 0.02, 0.7, 0.06, 0.12, 0.9)] for i in range(40)]
    assert not gamelayout.find_facecam({"times": times, "faces": moving})["found"]
    central = [[(0.5, 0.5, 0.06, 0.12, 0.9)] for _ in range(40)]
    res = gamelayout.find_facecam({"times": times, "faces": central})
    assert not res["found"] and "middle" in res["reason"]
    manual = gamelayout.find_facecam({"times": times, "faces": central}, (0.7, 0.0, 0.3, 0.3))
    assert manual["found"] and manual["method"] == "manual"


def test_full_screen_camera_shots_are_found():
    times = [i * 0.2 for i in range(30)]
    faces = [[(0.15, 0.75, 0.08, 0.18, 0.9)] if not 10 <= i < 20 else
             [(0.45, 0.5, 0.25, 0.5, 0.9)] for i in range(30)]
    cam = gamelayout.find_facecam({"times": times, "faces": faces})
    shots = gamelayout.camera_shots({"times": times, "faces": faces, "fps": 5}, cam)
    assert len(shots) == 1 and shots[0][0] == pytest.approx(2.0) and shots[0][1] == pytest.approx(4.0)


@needs_ffmpeg
def test_bordered_webcam_rectangle_is_snapped_in_real_frames(tmp_path):
    video = make_video(tmp_path / "cam.mp4", seconds=3, car=lambda t: (0.3 + 0.1 * t, 0.4))
    samples = gamelayout.sample(video, 0, 3, detector=None, faces=NO_FACES)
    region, edges = gamelayout.snap_rectangle(samples["gray"], (0.0, 0.58, 0.29, 0.42))
    assert "top" in edges and "right" in edges
    assert abs(region[1] - 0.62) < 0.02 and abs(region[0] + region[2] - 0.25) < 0.02


# ------------------------------------------------------------ tracking (real video)

@needs_ffmpeg
def test_vehicle_is_followed_with_safe_margins_and_smooth_moves(tmp_path):
    # The car drives through the gameplay right of the webcam: the crop may
    # never take in the webcam's columns (no streamer inside the gameplay).
    video = make_video(tmp_path / "drive.mp4", seconds=8,
                       car=lambda t: (0.32 + 0.06 * t, 0.45 + 0.03 * math.sin(t)))
    samples, plan = analyse(video, 8, manual_cam=(0.0, 0.62, 0.25, 0.38))
    assert plan["subject"]["classes"].get("car", 0) > 0.9
    assert plan["status"]["tracking"] == "tracked"
    half = plan["crop_w"] / 2
    centres = [c for _, c in plan["path"]]
    cam_right = 0.25
    for t, c in plan["path"]:
        x = 0.32 + 0.06 * t
        if kind_at(plan, t) == "track":
            assert c - half <= x - 0.05 and x + 0.05 <= c + half, f"car leaves the crop at {t}"
        assert half - 1e-4 <= c <= 1 - half + 1e-4
        assert c - half >= cam_right, f"the crop takes in the webcam at {t}"
    steps = [abs(b - a) for a, b in zip(centres, centres[1:])]
    assert max(steps) < 0.06, "no jumps"
    assert centres[-1] - centres[0] > 0.2, "the crop really follows the car"


@needs_ffmpeg
def test_subject_leaving_uses_the_wide_view_and_is_reacquired(tmp_path):
    def car(t):
        if 3.0 <= t < 6.0:
            return None                      # drove out of the picture
        return (0.3 + 0.05 * t, 0.5) if t < 3 else (0.7 - 0.04 * (t - 6.0), 0.5)
    video = make_video(tmp_path / "exit.mp4", seconds=10, car=car)
    samples, plan = analyse(video, 10, manual_cam=(0.0, 0.62, 0.25, 0.38))
    assert kind_at(plan, 1.5) == "track"
    assert kind_at(plan, 4.8) == "wide", "uncertain position: the whole frame, not a guess"
    assert kind_at(plan, 9.0) == "track", "picked up again after it came back"
    frames = gamelayout.track_subject(samples, (0.0, 0.62, 0.25, 0.38))
    states = {round(f["t"], 1): f["state"] for f in frames}
    assert states[3.4] == "predicted", "short-term motion prediction first"
    assert states[5.0] in ("lost", "none")


@needs_ffmpeg
def test_same_subject_is_reacquired_after_a_short_loss(tmp_path):
    car = (lambda t: None if 3.0 <= t < 4.2 else (0.33 + 0.05 * t, 0.5))
    video = make_video(tmp_path / "blink.mp4", seconds=7, car=car)
    samples, plan = analyse(video, 7, manual_cam=(0.0, 0.62, 0.25, 0.38))
    frames = gamelayout.track_subject(samples, (0.0, 0.62, 0.25, 0.38))
    before = {f["track"] for f in frames if f["t"] < 3.0 and f["state"] == "observed"}
    after = {f["track"] for f in frames if f["t"] > 4.4 and f["state"] == "observed"}
    assert len(before) == 1 and before == after, "same track id after the loss"
    assert {k for _, _, k in plan["segments"]} == {"track"}, "short loss: no view switch"


@needs_ffmpeg
def test_person_entering_a_vehicle_hands_the_subject_to_the_vehicle(tmp_path):
    person = (lambda t: (0.33 + 0.05 * t, 0.5) if t < 2.5 else None)
    car = (lambda t: None if t < 1.0 else (0.45, 0.5) if t < 2.5 else
           (0.45 + 0.08 * (t - 2.5), 0.5))
    video = make_video(tmp_path / "enter.mp4", seconds=7, car=car, person=person)
    samples, plan = analyse(video, 7, manual_cam=(0.0, 0.62, 0.25, 0.38))
    frames = gamelayout.track_subject(samples, (0.0, 0.62, 0.25, 0.38))
    early = [f["cls"] for f in frames if f["t"] < 1.0 and f["state"] == "observed"]
    assert early and all(c == "person" for c in early), "the person is followed first"
    handed = [f["cls"] for f in frames if 2.55 < f["t"] < 3.0 and f["state"] == "observed"]
    assert handed and all(c == "car" for c in handed), "handed over when the person got in"
    late = [f["cls"] for f in frames if f["t"] > 3.5 and f["state"] == "observed"]
    assert late and all(c == "car" for c in late)
    assert kind_at(plan, 6.0) == "track"


@needs_ffmpeg
def test_low_confidence_or_no_detector_falls_back_to_the_wide_view(tmp_path):
    video = make_video(tmp_path / "none.mp4", seconds=4, car=None)
    samples, plan = analyse(video, 4, manual_cam=(0.0, 0.62, 0.25, 0.38))
    assert {k for _, _, k in plan["segments"]} == {"wide"}
    assert plan["status"]["tracking"].startswith("wide view")
    samples["detector"] = None
    w, h = gamelayout.probe_size(video)
    off = gamelayout.plan(samples, 4, w, h, 1080, 1248, "track", plan["facecam"])
    assert off["status"]["tracking"].startswith("off") and off["subject"] is None


def test_subject_too_big_for_the_crop_is_shown_wide():
    times = [i * 0.2 for i in range(40)]
    frames = [{"t": t, "state": "observed", "box": (0.1, 0.3, 0.9, 0.9), "cls": "car",
               "v": (0, 0)} for t in times]
    path, kinds = gamelayout.plan_path(frames, 0.49)
    assert set(kinds) == {"big"}
    assert gamelayout.segments_from(times, kinds, 8.0, 0.2) == [(0.0, 8.0, "wide")]


def test_short_tracked_runs_and_gaps_do_not_flicker():
    times = [i * 0.2 for i in range(60)]
    kinds = (["track"] * 20 + ["unknown"] * 4 + ["track"] * 20 + ["big"] * 2 +
             ["track"] * 6 + ["unknown"] * 8)
    segs = gamelayout.segments_from(times, kinds, 12.0, 0.2)
    assert segs == [(0.0, 10.4, "track"), (10.4, 12.0, "wide")]


# ------------------------------------------------------------ rendering (real ffmpeg)

def _frame(path, t, size=(1080, 1920)):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(path),
                          "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(size[1], size[0], 3)


def _green(img):
    b, g, r = img[..., 0].astype(int), img[..., 1].astype(int), img[..., 2].astype(int)
    return (g > 150) & (r < 90) & (b < 90)


def _red(img):
    b, g, r = img[..., 0].astype(int), img[..., 1].astype(int), img[..., 2].astype(int)
    return (r > 150) & (g < 90) & (b < 90)


@pytest.fixture
def color_detector(monkeypatch):
    import vision
    monkeypatch.setattr(vision, "load_detector", lambda directory=None: ColorDetector())


@needs_ffmpeg
def test_stream_render_layout_sync_and_integrity(tmp_path, color_detector, monkeypatch):
    monkeypatch.setenv("CHOPIFY_ENCODER", "x264")
    src = make_video(tmp_path / "game.mp4", seconds=8, car=lambda t: (0.3 + 0.06 * t, 0.42),
                     flash=4.0, beep=4.0)
    words = [{"word": w, "start": 1.0 + i * 0.5, "end": 1.4 + i * 0.5}
             for i, w in enumerate("the car is driving away now".split())]
    out = render_clips.render({"id": "t1", "start": 1.0, "end": 7.0, "hook": "stream test"},
                              words, src, 640, 360, tmp_path, "9:16", out_dir=tmp_path,
                              layout="stream",
                              stream={"facecam": (0.0, 0.62, 0.25, 0.38), "split": 0.35})
    meta = json.loads(out.with_suffix(".meta.json").read_text(encoding="utf-8"))
    info = meta["render"]["stream"]
    assert info["applied"] and info["facecam"]["method"] == "manual"
    assert info["panels"] == {"top": [1080, 672], "bottom": [1080, 1248]}
    check = meta["render"]["verified"]
    assert check["ok"] and check["decoded"] and (check["width"], check["height"]) == (1080, 1920)
    assert abs(check["duration"] - 6.0) < 0.2
    for t in (0.5, 2.0, 5.0):
        img = _frame(out, t)
        top, bottom = img[:672], img[672:]
        assert _green(top).mean() > 0.2, "facecam fills the top panel"
        assert _green(bottom).mean() < 0.002, "facecam is not duplicated in the gameplay"
        ys, xs = np.nonzero(_red(bottom))
        assert len(xs) > 200, "the car is visible in the gameplay panel"
        assert xs.min() > 20 and xs.max() < 1060, "the car is not cut off at the edges"
    # audio / video sync: the beep and the white flash are both at source 4.0 s
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-ac", "1", "-ar", "48000",
                          "-f", "s16le", "-"], capture_output=True, check=True).stdout
    audio = np.abs(np.frombuffer(pcm, np.int16).astype(int))
    beep_at = int(np.argmax(audio > 3000)) / 48000.0
    lum = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-vf",
                          "crop=1080:1248:0:672,scale=32:32,format=gray", "-f", "rawvideo", "-"],
                         capture_output=True, check=True).stdout
    frames = np.frombuffer(lum, np.uint8).reshape(-1, 32 * 32).mean(axis=1)
    rate = len(frames) / check["duration"]
    flash_at = int(np.argmax(frames > 200)) / rate
    assert abs(beep_at - 3.0) < 0.05 and abs(flash_at - 3.0) < 0.06
    assert abs(beep_at - flash_at) < 0.05, "audio and video stay in sync"
    # subtitles are timed to the clip: "car" is spoken at source 1.5 s
    srt = out.with_suffix(".srt").read_text(encoding="utf-8")
    starts = [line.split(" --> ")[0] for line in srt.splitlines() if " --> " in line]
    assert starts and starts[0] == "00:00:00,000", "first word at the clip start"
    last_end = srt.strip().splitlines()
    ends = [line.split(" --> ")[1] for line in srt.splitlines() if " --> " in line]
    assert ends[-1] <= "00:00:03,900", "last word (source 3.9 s) ends at 2.9 s"


@needs_ffmpeg
def test_stream_render_without_a_facecam_falls_back_and_says_why(tmp_path, color_detector,
                                                                  monkeypatch):
    monkeypatch.setenv("CHOPIFY_ENCODER", "x264")
    src = make_video(tmp_path / "nocam.mp4", seconds=4, cam=False, car=lambda t: (0.5, 0.5))
    out = render_clips.render({"id": "t2", "start": 0.5, "end": 3.5, "hook": "no cam"},
                              [], src, 640, 360, tmp_path, "9:16", out_dir=tmp_path,
                              layout="stream", stream={})
    meta = json.loads(out.with_suffix(".meta.json").read_text(encoding="utf-8"))
    assert meta["render"]["stream"]["applied"] is False
    assert "Mark the facecam region" in meta["render"]["stream"]["reason"]
    assert meta["render"]["framing"]["mode"] != "stream"
    assert meta["render"]["verified"]["ok"]


@needs_ffmpeg
def test_rendering_twice_keeps_the_first_clip(tmp_path, monkeypatch):
    monkeypatch.setenv("CHOPIFY_ENCODER", "x264")
    src = make_video(tmp_path / "twice.mp4", seconds=3, cam=False)
    seg = {"id": "t3", "start": 0.0, "end": 2.0, "hook": "same"}
    a = render_clips.render(seg, [], src, 640, 360, tmp_path, "16:9", out_dir=tmp_path)
    b = render_clips.render(seg, [], src, 640, 360, tmp_path, "16:9", out_dir=tmp_path)
    assert a != b and a.exists() and b.exists() and b.name.endswith("-2.mp4")


@needs_ffmpeg
def test_story_render_measures_the_encoded_file_against_its_limits(tmp_path, monkeypatch):
    # a real encode: the file's own ffprobe duration decides, and a file outside
    # the limits is never exported
    monkeypatch.setenv("CHOPIFY_ENCODER", "x264")
    src = make_video(tmp_path / "limits.mp4", seconds=3, cam=False)
    seg = {"id": "lim", "start": 0.0, "end": 2.0, "hook": "limits"}
    out = tmp_path / "out"
    with pytest.raises(render_clips.DurationError, match="under the 2.5s minimum"):
        render_clips.render(seg, [], src, 640, 360, tmp_path, "16:9", out_dir=out,
                            duration_limits=(2.5, 120))
    assert not list(out.glob("*.mp4")) and not list(out.glob("*.srt"))
    ok = render_clips.render(seg, [], src, 640, 360, tmp_path, "16:9", out_dir=out,
                             duration_limits=(1.9, 120))
    meta = json.loads(ok.with_suffix(".meta.json").read_text(encoding="utf-8"))
    assert ok.exists() and 1.9 <= meta["render"]["verified"]["duration"] <= 120


# ------------------------------------------------------------ visual verification

def test_visual_check_separates_seen_unseen_and_unverifiable():
    car = {"cls": "car", "conf": 0.8, "box": (0.4, 0.5, 0.6, 0.7)}
    frames = [{"faces": [], "objects": [car]} for _ in range(10)]
    expected = visual_check.expectations("We steal a car and the police chase us")
    labels = [e[0] for e in expected]
    assert "vehicle" in labels and "people" in labels
    res = visual_check.summarize(frames, None, expected)
    assert res["status"] == "partly"
    assert {c["claim"]: c["status"] for c in res["checks"]} == {"vehicle": "seen",
                                                                "people": "not_seen"}
    heli = visual_check.summarize(frames, None, visual_check.expectations("the helicopter"))
    assert heli["status"] == "unverifiable" and heli["unverified"] == ["helicopter"]
    none = visual_check.summarize([{"faces": [], "objects": []}] * 10, None,
                                  visual_check.expectations("driving the car"))
    assert none["status"] == "not_seen"


def test_visual_check_ignores_the_streamer_and_camera_shots():
    streamer = {"cls": "person", "conf": 0.9, "box": (0.0, 0.55, 0.28, 1.0)}
    frames = [{"faces": [], "objects": [streamer]} for _ in range(10)]
    frames += [{"faces": [(0.5, 0.5, 0.3, 0.6, 0.9)], "objects": [streamer]}] * 5
    res = visual_check.summarize(frames, (0.0, 0.54, 0.28, 1.0),
                                 visual_check.expectations("this guy attacks us"))
    assert res["status"] == "not_seen" and res["camera_frames"] == 5


# ------------------------------------------------------------ real model, real video

@pytest.mark.skipif(not GTA.exists() or not FFMPEG, reason="local GTA project not present")
def test_real_gta_source_facecam_and_subjects_are_detected():
    import vision
    if vision.load_detector() is None:
        pytest.skip("NanoDet model not available")
    samples = gamelayout.sample(GTA, 470, 6, fps=2, detector=vision.load_detector())
    cam = gamelayout.find_facecam(samples)
    assert cam["found"] and cam["region"][0] < 0.05 and cam["region"][1] > 0.45
    classes = {o["cls"] for objs in samples["objects"] for o in objs}
    assert "person" in classes


@needs_ffmpeg
def test_visual_check_annotates_a_real_project_and_moves_unconfirmed_stories(
        tmp_path, color_detector, monkeypatch):
    monkeypatch.setenv("CHOPIFY_VISUAL_CHECK", "1")
    video = make_video(tmp_path / "src.mp4", seconds=8, car=lambda t: (0.4 + 0.03 * t, 0.4))
    project = tmp_path / "p"
    project.mkdir()

    def cand(start, end, hook, text):
        return {"start": start, "end": end, "duration": end - start, "hook": hook,
                "overall": 8.0, "quality": 8.0, "story": {"text": text},
                "evidence": {"transcript": True, "audio": False, "visual": None}}
    segments = [cand(0.0, 4.0, "Car theft", "we steal this car and drive off"),
                cand(4.0, 8.0, "Plane landing", "the plane is landing at the airport")]
    (project / "segments.json").write_text(json.dumps(segments), encoding="utf-8")
    (project / "selection.json").write_text(json.dumps(
        {"mode": "story", "source_duration": 8.0, "review": [], "diagnostics": {"good": 2}}),
        encoding="utf-8")
    selection = visual_check.annotate(project, video)
    kept = json.loads((project / "segments.json").read_text(encoding="utf-8"))
    assert [c["hook"] for c in kept] == ["Car theft"]
    assert kept[0]["visual"]["status"] == "verified"
    assert kept[0]["evidence"]["visual"] == "verified"
    assert kept[0]["evidence"]["visual_seen"] == ["vehicle"]
    moved = selection["review"][0]
    assert moved["hook"] == "Plane landing" and "not visually confirmed" in moved["why"]
    assert selection["diagnostics"]["visual_check"]["moved_to_review"] == 1
    assert selection["diagnostics"]["signals"]["visual"] is True
    # cached: a second check samples nothing new
    monkeypatch.setattr(visual_check, "sample_range",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("resampled")))
    (project / "segments.json").write_text(json.dumps(segments), encoding="utf-8")
    visual_check.annotate(project, video)


def test_stretches_without_the_webcam_are_found_and_not_shown_as_the_streamer():
    times = [i * 0.2 for i in range(40)]
    cam = {"found": True, "region": (0.0, 0.55, 0.28, 0.45), "method": "face"}
    faces = [[] if 10 <= i < 20 or i in (30, 31) else [(0.15, 0.75, 0.08, 0.18, 0.9)]
             for i in range(40)]
    # streamer looking down at 25-28: no face, but the person box is still there
    objects = [[{"cls": "person", "conf": 0.6, "box": (0.0, 0.6, 0.27, 1.0)}]
               if 25 <= i < 29 else [] for i in range(40)]
    for i in range(25, 29):
        faces[i] = []
    hidden = gamelayout.hidden_facecam({"times": times, "faces": faces, "objects": objects,
                                        "fps": 5}, cam)
    assert hidden == [(2.0, 4.0)], "only the 2 s gap; a 0.4 s blink is not a gap"


def test_story_clip_boundaries_snap_to_whole_sentences_in_refined_timing():
    words = [{"word": w, "start": s, "end": e} for w, s, e in (
        ("Dang!", 10.0, 10.3), ("I", 11.0, 11.4), ("gotta", 11.4, 11.6), ("go", 11.6, 11.9),
        ("home.", 11.9, 12.2), ("Next", 12.4, 12.6), ("thing.", 12.6, 13.0))]
    snapped = projects.snap_to_words({"start": 0.2, "end": 11.2, "hook": "x"}, words, 120)
    assert snapped["end"] == pytest.approx(12.4) and "snapped" in snapped["boundaries"]["notes"][0]
    words[0]["start"] = 0.0
    snapped = projects.snap_to_words({"start": 0.2, "end": 10.5, "hook": "x"}, words, 120)
    assert snapped["start"] == 0.0 and snapped["end"] == 10.5, "finished sentence kept"
    # a sentence that finishes well past the old 4 s slack is still finished
    long = words[:2] + [{"word": "and", "start": 11.4 + k * 0.3, "end": 11.6 + k * 0.3}
                        for k in range(30)]
    snapped = projects.snap_to_words({"start": 0.0, "end": 11.2, "hook": "x"}, long, 120)
    assert snapped["end"] == pytest.approx(20.5)
    assert projects.snap_to_words({"start": 0.0, "end": 10.6, "hook": "x"}, words,
                                  120)["end"] == 10.6


def test_snap_finishes_a_sentence_that_overlaps_the_padding():
    words = [{"word": w, "start": s, "end": e} for w, s, e in (
        ("I", 1.0, 1.2), ("left.", 1.2, 2.0), ("Let", 1.95, 2.1), ("me", 2.1, 2.2),
        ("go.", 2.2, 2.4), ("Later", 4.0, 4.4))]
    snapped = projects.snap_to_words({"start": 0.0, "end": 1.5, "hook": "x"}, words, 120)
    assert snapped["end"] == pytest.approx(2.6), "no 'Let me' fragment at the end"

STORY = {"clip_mode": "story", "min_len": 75, "max_len": 120, "aspect": "9:16"}


def _talk(start, end, step=0.5, last_word="done."):
    """One sentence of evenly spaced words from ``start``; it ends at ``end``."""
    words, t = [], start
    while t + step < end:
        words.append({"word": "and", "start": round(t, 3), "end": round(t + step - 0.05, 3)})
        t += step
    words.append({"word": last_word, "start": round(t, 3), "end": round(end, 3)})
    return words


def _assert_whole(clip, words, lo=75.0, hi=120.0):
    """Duration inside [lo, hi]; no word cut by either boundary; the clip
    starts at a sentence start and ends after a sentence end."""
    start, end = clip["start"], clip["end"]
    assert lo <= end - start <= hi, end - start
    assert not any(w["start"] < start < w["end"] or w["start"] < end < w["end"]
                   for w in words), "a boundary cuts a word"
    inside = [w for w in words if w["start"] >= start and w["end"] <= end]
    before = [w for w in words if w["end"] <= start]
    assert inside[-1]["word"].endswith((".", "!", "?")), "ends mid-sentence"
    assert not before or before[-1]["word"].endswith((".", "!", "?")), "starts mid-sentence"
    assert projects.length_problem(clip, STORY) is None


def test_story_exactly_75s_whose_last_word_crosses_the_end_finishes_the_sentence():
    words = [{"word": "Start.", "start": 0.0, "end": 0.5}] + _talk(1.0, 74.8) \
        + _talk(74.9, 78.0) + _talk(80.0, 90.0)
    # 74.9-75.3 "and" straddles the 75.0 end; its sentence ends at 78.0
    clip = projects.snap_to_words({"start": 0.0, "end": 75.0, "hook": "x"}, words, 120,
                                  min_len=75)
    assert clip["end"] == pytest.approx(78.2)
    _assert_whole(clip, words)


def test_story_whose_last_sentence_finishes_slightly_after_the_end():
    words = [{"word": "Start.", "start": 0.0, "end": 0.5}] + _talk(1.0, 80.3) \
        + _talk(82.0, 90.0)
    clip = projects.snap_to_words({"start": 0.0, "end": 80.0, "hook": "x"}, words, 120,
                                  min_len=75)
    assert clip["end"] == pytest.approx(80.5)
    _assert_whole(clip, words)


def test_story_sentence_ending_beyond_the_old_snap_slack_is_finished_within_120s():
    # the sentence cut at 80 s ends at 95 s: 15 s later, far past 4 s
    words = [{"word": "Start.", "start": 0.0, "end": 0.5}] + _talk(1.0, 60.0) \
        + _talk(60.5, 95.0) + _talk(97.0, 110.0)
    clip = projects.snap_to_words({"start": 0.0, "end": 80.0, "hook": "x"}, words, 120,
                                  min_len=75)
    assert clip["end"] == pytest.approx(95.2) and "boundary_problem" not in clip
    _assert_whole(clip, words)


def test_story_whose_sentence_would_pass_120s_ends_on_the_previous_sentence_or_needs_review():
    words = [{"word": "Start.", "start": 0.0, "end": 0.5}] + _talk(1.0, 90.0) \
        + _talk(90.5, 130.0)
    # finishing the sentence cut at 110 s needs 130.2 s: end on the one before
    clip = projects.snap_to_words({"start": 0.0, "end": 110.0, "hook": "x"}, words, 120,
                                  min_len=75)
    assert clip["end"] == pytest.approx(90.2)
    _assert_whole(clip, words)
    # ...unless that one is under the minimum: no valid boundary, review
    words = [{"word": "Start.", "start": 0.0, "end": 0.5}] + _talk(1.0, 60.0) \
        + _talk(60.5, 130.0)
    clip = projects.snap_to_words({"start": 0.0, "end": 110.0, "hook": "x"}, words, 120,
                                  min_len=75)
    assert clip["needs_review"] and "No complete-sentence ending fits 75-120 s" in \
        clip["boundary_problem"]
    assert (clip["start"], clip["end"]) == (0.0, 110.0), "not cut to fit"
    with pytest.raises(AssertionError):
        _assert_whole(clip, words)


def test_story_that_would_render_at_74_5s_is_extended_to_the_minimum():
    # complete sentences, but only 74.5 s: the pause after it is used...
    words = [{"word": "Start.", "start": 0.0, "end": 0.5}] + _talk(1.0, 74.3) \
        + _talk(77.0, 85.0)
    assert projects.length_problem({"start": 0.0, "end": 74.5}, STORY), \
        "74.5 s is under a 75 s minimum (no tolerance)"
    clip = projects.snap_to_words({"start": 0.0, "end": 74.5, "hook": "x"}, words, 120,
                                  min_len=75)
    assert clip["end"] == pytest.approx(75.15)
    _assert_whole(clip, words)
    # ...or, when the next sentence starts right away, that whole sentence
    words = [{"word": "Start.", "start": 0.0, "end": 0.5}] + _talk(1.0, 74.3) \
        + _talk(74.6, 79.0) + _talk(81.0, 85.0)
    clip = projects.snap_to_words({"start": 0.0, "end": 74.5, "hook": "x"}, words, 120,
                                  min_len=75)
    assert clip["end"] == pytest.approx(79.2)
    _assert_whole(clip, words)
    # ...and with no complete sentence left before 120 s it needs review
    words = [{"word": "Start.", "start": 0.0, "end": 0.5}] + _talk(1.0, 74.3) \
        + _talk(74.6, 125.0)
    clip = projects.snap_to_words({"start": 0.0, "end": 74.5, "hook": "x"}, words, 120,
                                  min_len=75)
    assert clip["needs_review"] and clip["boundary_problem"].startswith("Too short: 74.5 s")


def test_story_with_valid_sentence_boundaries_is_unchanged():
    words = [{"word": "Before.", "start": 0.0, "end": 0.6}] + _talk(2.0, 95.0) \
        + _talk(97.0, 105.0)
    segment = {"start": 1.85, "end": 95.35, "hook": "x"}
    assert projects.snap_to_words(segment, words, 120, min_len=75) is segment
    _assert_whole(segment, words)


def test_story_start_inside_a_sentence_moves_to_its_beginning():
    words = [{"word": "Before.", "start": 0.0, "end": 0.6}] + _talk(2.0, 10.0) \
        + _talk(10.5, 95.0)
    clip = projects.snap_to_words({"start": 5.0, "end": 95.2, "hook": "x"}, words, 120,
                                  min_len=75)
    assert clip["start"] == pytest.approx(1.9)
    _assert_whole(clip, words)


def test_rendered_story_duration_is_checked_on_the_encoded_file():
    # the encoded file itself, not the planned segment, must meet the limits
    with pytest.raises(render_clips.DurationError, match="74.96s, under the 75s minimum"):
        render_clips.check_story_duration({"ok": True, "duration": 74.96}, (75, 120))
    assert render_clips.check_story_duration({"ok": True, "duration": 75.0}, (75, 120)) is None
    with pytest.raises(render_clips.DurationError, match="over the 120s limit"):
        render_clips.check_story_duration({"ok": True, "duration": 120.04}, (75, 120))
    assert render_clips.check_story_duration({"ok": True, "duration": 30.0}, None) is None
