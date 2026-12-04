"""Gaming Shorts: the streamer and the gameplay are composed into two separate
panels (streamer on top, gameplay below) with no overlap and no duplicate.

The generated videos paint every streamer pixel in colours the gameplay never
uses (magenta webcam, white border, cyan corner markers, a yellow "face"), so
rendered frames can be checked pixel by pixel:

* the whole webcam (all four corner markers) is visible in the top panel, at
  its own aspect ratio, on a dark background;
* not one streamer pixel reaches the gameplay panel;
* the gameplay fills its panel (no dark bars) and is not stretched (the
  square "car" stays square).
"""
import json
import re
import shutil
import subprocess

import numpy as np
import pytest

import gamelayout
import projects
import render_clips

FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg is required")

OUT_W, OUT_H = 1080, 1920
TOP_H = 730                               # 38 % of 1920, even


# ------------------------------------------------------------ pixel classes

def _ch(img):
    return img[..., 2].astype(int), img[..., 1].astype(int), img[..., 0].astype(int)


def magenta(img):
    r, g, b = _ch(img)
    return (r > 170) & (b > 170) & (g < 90)


def cyan(img):
    r, g, b = _ch(img)
    return (g > 170) & (b > 170) & (r < 90)


def yellow(img):
    r, g, b = _ch(img)
    return (r > 170) & (g > 170) & (b < 90)


def white(img):
    r, g, b = _ch(img)
    return (r > 200) & (g > 200) & (b > 200)


def streamer(img):
    return magenta(img) | cyan(img) | yellow(img) | white(img)


def red(img):
    r, g, b = _ch(img)
    return (r > 170) & (g < 80) & (b < 80)


def car_box(img):
    """(x1, y1, x2, y2) of the largest red blob, or None."""
    import cv2
    n, _, stats, _ = cv2.connectedComponentsWithStats(red(img).astype(np.uint8), 8)
    if n < 2:
        return None
    i = 1 + int(np.argmax(stats[1:, 4]))
    x, y, w, h, area = stats[i]
    return (x, y, x + w, y + h) if area >= 30 else None


def luma(img):
    r, g, b = _ch(img)
    return 0.299 * r + 0.587 * g + 0.114 * b


# ------------------------------------------------------------ test doubles

class RedCarDetector:
    """Real pixel detector for the generated video: the red square is a car."""
    name = "red-car-test-detector"

    def detect(self, frame):
        h, w = frame.shape[:2]
        box = car_box(frame)
        if box is None:
            return []
        return [{"cls": "car", "conf": 0.9,
                 "box": (box[0] / w, box[1] / h, box[2] / w, box[3] / h)}]


def yellow_faces(kind, detector, frame):
    """Real pixel face finder for the generated video: the yellow block."""
    h, w = frame.shape[:2]
    ys, xs = np.nonzero(yellow(frame))
    if len(xs) < 10:
        return []
    fw, fh = (xs.max() + 1 - xs.min()) / w, (ys.max() + 1 - ys.min()) / h
    return [((xs.min() + xs.max() + 1) / 2 / w, (ys.min() + ys.max() + 1) / 2 / h, fw, fh, 0.95)]


@pytest.fixture
def fake_vision(monkeypatch):
    import vision
    monkeypatch.setattr(vision, "load_detector", lambda directory=None: RedCarDetector())
    monkeypatch.setattr(gamelayout, "face_detector", lambda: ("none", None))
    monkeypatch.setattr(gamelayout, "faces_in", yellow_faces)
    monkeypatch.setenv("CHOPIFY_ENCODER", "x264")


# ------------------------------------------------------------ generated video

def make_stream_video(path, cam, seconds=5.0, fps=30, size=(1280, 720), car=None,
                      face_motion=0.0):
    """Panning gameplay texture with a bordered magenta webcam at ``cam`` (normalized
    x, y, w, h), cyan markers in its four corners and a yellow face that
    sways by ``face_motion`` of the webcam width. ``car(t)`` -> (cx, cy)
    places a 48 px red square."""
    w, h = size
    rng = np.random.default_rng(7)
    texture = rng.integers(50, 141, (h, w, 3), dtype=np.uint8)
    texture = np.repeat(np.repeat(texture[::8, ::8], 8, axis=0), 8, axis=1)[:h, :w].copy()
    x1, y1 = int(round(cam[0] * w)), int(round(cam[1] * h))
    x2, y2 = int(round((cam[0] + cam[2]) * w)), int(round((cam[1] + cam[3]) * h))
    cw, ch = x2 - x1, y2 - y1
    m = max(8, int(0.14 * min(cw, ch)))
    fwid, fhei = int(0.2 * cw), int(0.3 * ch)
    proc = subprocess.Popen(["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
                             "-s", f"{w}x{h}", "-r", str(fps), "-i", "-", "-f", "lavfi", "-i",
                             f"sine=frequency=440:duration={seconds}", "-c:v", "libx264",
                             "-preset", "ultrafast", "-crf", "10", "-g", "15", "-pix_fmt",
                             "yuv420p", "-c:a", "aac", "-shortest", str(path)],
                            stdin=subprocess.PIPE)
    for i in range(int(seconds * fps)):
        t = i / fps
        img = np.roll(texture, int(90 * t), axis=1)    # the game camera pans
        if car:
            cx, cy = car(t)
            px, py = int(cx * w), int(cy * h)
            img[max(0, py - 24):py + 24, max(0, px - 24):px + 24] = (0, 0, 230)
        img[y1:y2, x1:x2] = (230, 0, 230)                       # BGR magenta
        img[y1:y1 + 4, x1:x2] = img[y2 - 4:y2, x1:x2] = 255     # white border
        img[y1:y2, x1:x1 + 4] = img[y1:y2, x2 - 4:x2] = 255
        for yy in (y1 + 6, y2 - 6 - m):                         # cyan corner markers
            for xx in (x1 + 6, x2 - 6 - m):
                img[yy:yy + m, xx:xx + m] = (230, 230, 0)
        sway = int(face_motion * cw * np.sin(2 * np.pi * t / 2.0))
        fx = x1 + (cw - fwid) // 2 + sway
        fy = y1 + (ch - fhei) // 2
        img[fy:fy + fhei, fx:fx + fwid] = (0, 230, 230)         # yellow face
        proc.stdin.write(img.tobytes())
    proc.stdin.close()
    assert proc.wait() == 0
    return path


def frame_at(path, t, size=(OUT_W, OUT_H)):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(path),
                          "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(size[1], size[0], 3)


def video_stream(path):
    info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json",
                                      str(path)], capture_output=True, text=True,
                                     check=True).stdout)
    return next(s for s in info["streams"] if s["codec_type"] == "video")


def assert_separated(img, cam_aspect, label=""):
    """The composed frame shows the whole webcam on top and only gameplay below."""
    top, bottom = img[:TOP_H], img[TOP_H:]
    # --- top: the complete webcam, aspect kept, on a dark background
    ys, xs = np.nonzero(streamer(top))
    assert len(xs) > 0.2 * top.shape[0] * top.shape[1], f"{label}: webcam fills the top panel"
    bx1, bx2, by1, by2 = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
    aspect = (bx2 - bx1) / float(by2 - by1)
    assert abs(aspect / cam_aspect - 1) < 0.04, \
        f"{label}: webcam not stretched or cropped (aspect {aspect:.3f} vs {cam_aspect:.3f})"
    # fitted (contain): it spans the panel in one direction, apart from the
    # thin safety margin (gamelayout.CAM_PAD) kept around the webcam
    assert bx2 - bx1 >= 0.92 * OUT_W or by2 - by1 >= 0.92 * TOP_H, \
        f"{label}: webcam fitted to the panel (contain), box {(bx1, by1, bx2, by2)}"
    box = top[by1:by2, bx1:bx2]
    bh, bw = box.shape[:2]
    for name, quad in (("top-left", box[:bh // 2, :bw // 2]), ("top-right", box[:bh // 2, bw // 2:]),
                       ("bottom-left", box[bh // 2:, :bw // 2]),
                       ("bottom-right", box[bh // 2:, bw // 2:])):
        assert cyan(quad).sum() > 100, f"{label}: {name} corner of the webcam is visible"
    outside = np.ones(top.shape[:2], bool)
    mx, my = int(0.05 * OUT_W), int(0.05 * TOP_H)          # the safety margin
    outside[max(0, by1 - my):by2 + my, max(0, bx1 - mx):bx2 + mx] = False
    if outside.any():
        assert luma(top)[outside].mean() < 40, f"{label}: leftover space is dark, not gameplay"
    # --- bottom: gameplay only, filling the panel
    leaked = int(streamer(bottom).sum())
    assert leaked == 0, f"{label}: {leaked} streamer pixels in the gameplay panel"
    lum = luma(bottom)
    assert lum.mean(axis=1).min() > 35, f"{label}: no dark rows in the gameplay panel"
    assert lum.mean(axis=0).min() > 35, f"{label}: no dark columns in the gameplay panel"


def assert_car_square(img, label=""):
    box = car_box(img[TOP_H:])
    assert box is not None and (box[2] - box[0]) * (box[3] - box[1]) > 1000, \
        f"{label}: the tracked car is visible in the gameplay"
    aspect = (box[2] - box[0]) / float(box[3] - box[1])
    assert abs(aspect - 1) < 0.1, f"{label}: gameplay not stretched (car aspect {aspect:.3f})"


# ------------------------------------------------------------ pure geometry

REGIONS = {
    "top-right corner": (0.7, 0.0, 0.3, 0.4),
    "upper middle": (0.35, 0.0, 0.3, 0.3),
    "bottom-left corner": (0.0, 0.62, 0.25, 0.38),
    "full-height side": (0.0, 0.0, 0.3, 1.0),
    "top band": (0.0, 0.0, 1.0, 0.35),
}


def test_default_split_is_38_62():
    assert gamelayout.SPLIT_DEFAULT == 0.38
    assert projects.DEFAULT_OPTIONS["split_ratio"] == 0.38
    assert render_clips._even(OUT_H * gamelayout.SPLIT_DEFAULT) == TOP_H


@pytest.mark.parametrize("name", list(REGIONS))
@pytest.mark.parametrize("size", [(1920, 1080), (1280, 720), (640, 360)])
def test_gameplay_area_never_overlaps_the_webcam(name, size):
    W, H = size
    panel = (OUT_W, OUT_H - TOP_H)
    cam = gamelayout.facecam_box(REGIONS[name], W, H)
    cx, cy, cw, ch = cam
    assert 0 <= cx and 0 <= cy and cx + cw <= W and cy + ch <= H
    area = gamelayout.gameplay_area(REGIONS[name], W, H, *panel)
    ax, ay, aw, ah = area["box"]
    gw, gh = area["crop"]
    assert 0 <= ax and 0 <= ay and ax + aw <= W and ay + ah <= H, "inside the source"
    assert gw <= aw and gh <= ah, "the crop fits inside the gameplay area"
    assert gw % 2 == 0 and gh % 2 == 0
    overlap_w = min(ax + aw, cx + cw) - max(ax, cx)
    overlap_h = min(ay + ah, cy + ch) - max(ay, cy)
    assert overlap_w <= 0 or overlap_h <= 0, f"{name}: gameplay area overlaps the webcam"
    assert abs(gw / float(gh) - panel[0] / float(panel[1])) < 0.02, "panel aspect (no stretch)"
    assert gh >= 0.5 * H, f"{name}: crop {gw}x{gh} is not an excessive zoom"


def test_gameplay_area_without_a_webcam_is_the_whole_picture():
    area = gamelayout.gameplay_area(None, 1920, 1080, OUT_W, OUT_H - TOP_H)
    assert area["box"] == (0, 0, 1920, 1080) and area["crop"][1] == 1080


def test_gameplay_area_respects_letterbox_bars():
    area = gamelayout.gameplay_area((0.7, 0.0, 0.3, 0.4), 1920, 1080, OUT_W, OUT_H - TOP_H,
                                    bars=(0.1, 0.1))
    ax, ay, aw, ah = area["box"]
    assert ay == 108 and ay + ah == 972, "the black bars are not gameplay"


def _crops(graph):
    return [tuple(int(v) for v in m) for m in
            re.findall(r"crop(?:@track)?=(\d+):(\d+):(\d+):(\d+)", graph)]


def _lay(region, path, segments, framing="track", **extra):
    return {"facecam": {"found": True, "region": region, "method": "manual"},
            "path": path, "segments": segments, "framing": framing, "bars": (0.0, 0.0),
            "camera_shots": [], "facecam_hidden": [], **extra}


@pytest.mark.parametrize("name", list(REGIONS))
def test_stream_graph_keeps_every_crop_inside_its_own_box(name):
    W, H = 1920, 1080
    region = REGIONS[name]
    # a path that tries to leave the gameplay area on both sides
    path = [(t / 10.0, 0.05 + 0.9 * (t % 20) / 19.0) for t in range(80)]
    lay = _lay(region, path, [(0.0, 8.0, "track")])
    graph = render_clips._stream_graph(W, H, OUT_W, OUT_H, TOP_H, lay, "c.cmd")
    area = gamelayout.gameplay_area(region, W, H, OUT_W, OUT_H - TOP_H)
    ax, ay, aw, ah = area["box"]
    gw, gh = area["crop"]
    cam = gamelayout.facecam_box(region, W, H)
    crops = _crops(graph)
    assert cam in [(c[2], c[3], c[0], c[1]) for c in crops], "the whole webcam is the top source"
    game = [c for c in crops if (c[0], c[1]) == (gw, gh)]
    assert game, graph
    for cw, ch, x, y in crops:
        assert x >= 0 and y >= 0 and x + cw <= W and y + ch <= H, f"crop {cw}:{ch}:{x}:{y}"
    xs = [int(line.split()[-1].rstrip(";")) for line in lay["_sendcmd"]]
    xs += [c[2] for c in game]
    assert min(xs) >= ax and max(xs) + gw <= ax + aw, "tracking never crosses into the webcam"
    for cw, ch, x, y in game:
        assert y >= ay and y + ch <= ay + ah
    # no full-frame layer, no patch hiding a webcam inside the gameplay
    assert "alphamerge" not in graph and "drawbox" not in graph
    assert "[0:v]" in graph and graph.count("[0:v]") == 1


def test_stream_graph_wide_framing_shows_only_the_gameplay_area():
    W, H = 1920, 1080
    region = REGIONS["top-right corner"]
    lay = _lay(region, [], [(0.0, 8.0, "wide")], framing="wide")
    graph = render_clips._stream_graph(W, H, OUT_W, OUT_H, TOP_H, lay, "c.cmd")
    ax, ay, aw, ah = gamelayout.gameplay_area(region, W, H, OUT_W, OUT_H - TOP_H)["box"]
    assert (aw, ah, ax, ay) in _crops(graph), "the wide view is cut to the gameplay area"


# ------------------------------------------------------------ rendered frames

CASES = {
    # facecam in a corner, car driving through the gameplay
    "corner": dict(cam=(0.7, 0.0, 0.3, 0.4), car=lambda t: (0.2 + 0.08 * t, 0.6)),
    # facecam in the upper part of the frame (top middle)
    "upper": dict(cam=(0.35, 0.0, 0.3, 0.32), car=lambda t: (0.3 + 0.08 * t, 0.7)),
    # streamer moving a lot inside the webcam, fast car
    "moving": dict(cam=(0.0, 0.0, 0.28, 0.38), car=lambda t: (0.45 + 0.1 * t, 0.55),
                   face_motion=0.3),
}


@needs_ffmpeg
@pytest.mark.parametrize("case", list(CASES))
def test_stream_render_separates_streamer_and_gameplay(case, tmp_path, fake_vision):
    spec = dict(CASES[case])
    cam = spec.pop("cam")
    src = make_stream_video(tmp_path / "game.mp4", cam, **spec)
    # captions (white/yellow) are spoken after the checked frames
    words = [{"word": w, "start": 3.8 + i * 0.15, "end": 3.9 + i * 0.15}
             for i, w in enumerate("we drive fast now".split())]
    out = render_clips.render({"id": "g1", "start": 0.0, "end": 4.5, "hook": "gaming " + case},
                              words, src, 1280, 720, tmp_path, "9:16", out_dir=tmp_path,
                              layout="stream", stream={})
    meta = json.loads(out.with_suffix(".meta.json").read_text(encoding="utf-8"))
    info = meta["render"]["stream"]
    assert info["applied"], info
    assert info["panels"] == {"top": [OUT_W, TOP_H], "bottom": [OUT_W, OUT_H - TOP_H]}
    video = video_stream(out)
    assert (video["width"], video["height"]) == (OUT_W, OUT_H)
    assert video.get("sample_aspect_ratio") in ("1:1", None)
    cam_aspect = (cam[2] * 1280) / (cam[3] * 720)
    for t in (0.6, 2.0, 3.6):
        img = frame_at(out, t)
        assert_separated(img, cam_aspect, f"{case} t={t}")
        assert_car_square(img, f"{case} t={t}")


@needs_ffmpeg
def test_auto_framed_facecam_clip_separates_streamer_and_gameplay(tmp_path, fake_vision,
                                                                   monkeypatch):
    """The user's case: layout "single", framing auto, a corner webcam -> the
    facecam mode. It used to crop the webcam and repeat a slice of it next to
    the gameplay."""
    cam = (0.7, 0.0, 0.3, 0.4)
    src = make_stream_video(tmp_path / "game.mp4", cam, car=lambda t: (0.25 + 0.06 * t, 0.6))
    import framing
    monkeypatch.setattr(framing, "analyze", lambda *a, **k: {})
    monkeypatch.setattr(framing, "plan", lambda *a, **k: {
        "mode": "facecam", "facecam": (0.85, 0.2, 0.06, 0.12), "stats": {}})
    out = render_clips.render({"id": "g2", "start": 0.0, "end": 4.5, "hook": "auto facecam"},
                              [{"word": "go", "start": 3.9, "end": 4.3}], src, 1280, 720,
                              tmp_path, "9:16", out_dir=tmp_path, framing_mode="auto")
    meta = json.loads(out.with_suffix(".meta.json").read_text(encoding="utf-8"))
    assert meta["render"]["framing"]["mode"] == "facecam"
    video = video_stream(out)
    assert (video["width"], video["height"]) == (OUT_W, OUT_H)
    assert video.get("sample_aspect_ratio") in ("1:1", None)
    cam_aspect = (cam[2] * 1280) / (cam[3] * 720)
    for t in (0.6, 2.0, 3.6):
        img = frame_at(out, t)
        assert_separated(img, cam_aspect, f"auto t={t}")
        assert_car_square(img, f"auto t={t}")
