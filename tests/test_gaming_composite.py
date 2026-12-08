"""Gaming Shorts: one fixed stacked layout, 1080 x 1920 - the streamer fills
the top panel (rows 0-729, 38 %), the gameplay fills the bottom panel (rows
730-1919, 62 %). No overlap, no floating webcam, no picture-in-picture.

The generated videos use colours that tell the regions apart: the webcam is
magenta with cyan corner markers and a yellow "face"; its white border is
the line between the two regions and belongs to neither panel; the gameplay
is a grey texture with a red square "car". Rendered frames are checked pixel
by pixel at the beginning, middle and end of each clip:

* the top panel holds only webcam pixels and fills every row and column,
  with the face whole and not stretched;
* the bottom panel holds no webcam pixel, fills every row and column, and
  the square car stays square;
* the seam rows 729 / 730 belong to their own panel.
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


def green(img):
    r, g, b = _ch(img)
    return (g > 170) & (r < 90) & (b < 90)


def orange(img):
    r, g, b = _ch(img)
    return (r > 170) & (g > 85) & (g < 165) & (b < 80)


def blobs(mask, min_area=20):
    """(x1, y1, x2, y2) of each connected blob of ``mask``."""
    import cv2
    n, _, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), 8)
    return [(x, y, x + w, y + h) for x, y, w, h, area in stats[1:] if area >= min_area]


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
                      face_motion=0.0, face_top=None, hud=None):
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
        for hx1, hy1, hx2, hy2, colour in (hud or ()):         # HUD / subtitles
            img[hy1:hy2, hx1:hx2] = colour
        img[y1:y2, x1:x2] = (230, 0, 230)                       # BGR magenta
        img[y1:y1 + 4, x1:x2] = img[y2 - 4:y2, x1:x2] = 255     # white border
        img[y1:y2, x1:x1 + 4] = img[y1:y2, x2 - 4:x2] = 255
        for yy in (y1 + 6, y2 - 6 - m):                         # cyan corner markers
            for xx in (x1 + 6, x2 - 6 - m):
                img[yy:yy + m, xx:xx + m] = (230, 230, 0)
        sway = int(face_motion * cw * np.sin(2 * np.pi * t / 2.0))
        fx = x1 + (cw - fwid) // 2 + sway
        fy = y1 + (ch - fhei) // 2 if face_top is None else y1 + face_top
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


def gameplay_px(img):
    """The gameplay texture: every channel mid-range (50-140 when generated);
    every streamer colour, and every blend of them, has a channel above 165."""
    r, g, b = _ch(img)
    hi = np.maximum(np.maximum(r, g), b)
    lo = np.minimum(np.minimum(r, g), b)
    return (lo >= 35) & (hi <= 165)


def webcam_like(img):
    """Streamer colours, including the blends where two of them meet after
    scaling (saturated, unlike the grey gameplay)."""
    r, g, b = _ch(img)
    hi = np.maximum(np.maximum(r, g), b)
    lo = np.minimum(np.minimum(r, g), b)
    return (streamer(img) | (hi - lo > 80)) & ~white(img)


def face_aspect(cam, size=(1280, 720)):
    """Width / height of the yellow face make_stream_video paints."""
    w, h = size
    cw = int(round((cam[0] + cam[2]) * w)) - int(round(cam[0] * w))
    ch = int(round((cam[1] + cam[3]) * h)) - int(round(cam[1] * h))
    return int(0.2 * cw) / float(int(0.3 * ch))


def assert_stacked(img, label="", face=None):
    """The fixed stacked layout: streamer only on top, gameplay only below."""
    assert img.shape[:2] == (OUT_H, OUT_W), f"{label}: 1080 x 1920"
    top, bottom = img[:TOP_H], img[TOP_H:]
    # --- 1. top panel: webcam pixels only, filling it (no bars, no gameplay)
    cam_px = webcam_like(top)
    assert cam_px.mean() > 0.97, f"{label}: top panel is the webcam ({cam_px.mean():.3f})"
    assert cam_px.mean(axis=1).min() > 0.95, f"{label}: webcam fills every top row"
    assert cam_px.mean(axis=0).min() > 0.95, f"{label}: webcam fills every top column"
    assert int(gameplay_px(top).sum()) < 50, f"{label}: gameplay pixels in the top panel"
    assert car_box(top) is None, f"{label}: the gameplay car in the top panel"
    assert int(white(top).sum()) == 0, f"{label}: the webcam border is not shown"
    # the face is whole (not cut at the panel edge) and not stretched
    ys, xs = np.nonzero(yellow(top))
    assert len(xs) > 500, f"{label}: the streamer's face is in the top panel"
    assert ys.min() > 2 and ys.max() < TOP_H - 3 and xs.min() > 2 and xs.max() < OUT_W - 3, \
        f"{label}: the face is not cut off"
    if face:
        aspect = (xs.max() + 1 - xs.min()) / float(ys.max() + 1 - ys.min())
        assert abs(aspect / face - 1) < 0.06, \
            f"{label}: streamer not stretched (face {aspect:.3f} vs {face:.3f})"
    # --- 2. bottom panel: no webcam pixel, gameplay filling it
    leaked = int(streamer(bottom).sum())
    assert leaked == 0, f"{label}: {leaked} streamer pixels in the gameplay panel"
    lum = luma(bottom)
    assert lum.mean(axis=1).min() > 35, f"{label}: no dark rows in the gameplay panel"
    assert lum.mean(axis=0).min() > 35, f"{label}: no dark columns in the gameplay panel"
    assert gameplay_px(bottom).mean() > 0.9, f"{label}: the bottom panel is gameplay"
    # --- 3. the seam: row 729 is streamer, row 730 is gameplay
    assert webcam_like(img[TOP_H - 1:TOP_H]).mean() > 0.95, f"{label}: row {TOP_H - 1} is webcam"
    assert gameplay_px(img[TOP_H:TOP_H + 1]).mean() > 0.8, f"{label}: row {TOP_H} is gameplay"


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
@pytest.mark.parametrize("size", [(1920, 1080), (1280, 720)])
@pytest.mark.parametrize("face", [None, "edge"])
def test_streamer_crop_fills_the_panel_from_inside_the_webcam(name, size, face):
    W, H = size
    region = REGIONS[name]
    x, y, w, h = region
    if face == "edge":        # a face near the webcam's edge: the crop follows it
        face = (x + 0.15 * w, y + 0.3 * h, 0.04, 0.08)
    cx, cy, cw, ch = gamelayout.streamer_crop(region, W, H, OUT_W, TOP_H, face)
    inset_x = (gamelayout.CAM_INSET + gamelayout.CAM_INSET_REL * w) * W
    inset_y = (gamelayout.CAM_INSET + gamelayout.CAM_INSET_REL * h) * H
    assert cx >= x * W + inset_x - 1e-6 and cy >= y * H + inset_y - 1e-6, "inside the webcam"
    assert cx + cw <= (x + w) * W - inset_x + 1e-6 and cy + ch <= (y + h) * H - inset_y + 1e-6
    assert cx % 2 == 0 and cy % 2 == 0 and cw % 2 == 0 and ch % 2 == 0
    # even sizes: within 2 % of the panel's aspect (invisible), never stretched
    assert abs(cw / float(ch) / (OUT_W / float(TOP_H)) - 1) < 0.02, "panel aspect: no stretch"
    bw = w * W - 2 * inset_x
    bh = h * H - 2 * inset_y
    assert cw >= bw - 4 or ch >= bh - 4, "the largest such crop (least zoom)"
    if face:
        fx, fy = face[0] * W, face[1] * H
        assert cx <= fx <= cx + cw and cy <= fy <= cy + ch, "the face stays in the panel"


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
    lay = _lay(region, [], [(0.0, 8.0, "track")])
    graph = render_clips._stream_graph(W, H, OUT_W, OUT_H, TOP_H, lay, "c.cmd")
    ax, ay, aw, ah = gamelayout.gameplay_area(region, W, H, OUT_W, OUT_H - TOP_H)["box"]
    cx, cy, cw, ch = gamelayout.streamer_crop(region, W, H, OUT_W, TOP_H)
    cam = gamelayout.facecam_box(region, W, H)
    assert f"[camsrc]crop={cw}:{ch}:{cx}:{cy},scale={OUT_W}:{TOP_H}" in graph
    # the gameplay source is exactly the gameplay area, and nothing else
    assert f"[gamesrc]crop={aw}:{ah}:{ax}:{ay}," in graph
    assert graph.count("[gamesrc]") == 2, "one input, one use"
    overlap_w = min(ax + aw, cam[0] + cam[2]) - max(ax, cam[0])
    overlap_h = min(ay + ah, cam[1] + cam[3]) - max(ay, cam[1])
    assert overlap_w <= 0 or overlap_h <= 0, "no webcam pixel in the gameplay (or its blur)"
    for w, h, x, y in _crops(graph):
        assert x >= 0 and y >= 0 and x + w <= W and y + h <= H, f"crop {w}:{h}:{x}:{y}"
    assert graph.endswith("vstack=inputs=2[base]"), "two panels stacked, nothing on top"
    assert "alphamerge" not in graph and "drawbox" not in graph and "pad=" not in graph
    assert "[0:v]" in graph and graph.count("[0:v]") == 1


@pytest.mark.parametrize("name", list(REGIONS))
def test_gameplay_is_fitted_whole_and_centred_over_its_own_blur(name):
    W, H = 1920, 1080
    region = REGIONS[name]
    graph = render_clips._stream_graph(W, H, OUT_W, OUT_H, TOP_H,
                                       _lay(region, [], [(0.0, 8.0, "track")]), "c.cmd")
    ax, ay, aw, ah = gamelayout.gameplay_area(region, W, H, OUT_W, OUT_H - TOP_H)["box"]
    bottom_h = OUT_H - TOP_H
    x, y, fw, fh = render_clips.contain_box(aw, ah, OUT_W, bottom_h)
    # contain: one side spans the panel, the whole area fits, aspect kept
    assert fw == OUT_W or fh == bottom_h
    assert fw <= OUT_W and fh <= bottom_h
    assert abs(fw / float(fh) / (aw / float(ah)) - 1) < 0.01, "gameplay not stretched"
    assert abs(x - (OUT_W - fw) / 2) <= 2 and abs(y - (bottom_h - fh) / 2) <= 2, "centred"
    assert f"[gamefg]scale={fw}:{fh}" in graph and f"overlay={x}:{y}[game]" in graph
    # the background: the same crop, enlarged, blurred and darker
    assert "[gamebg]scale=" in graph and "force_original_aspect_ratio=increase" in graph
    assert "gblur" in graph and "brightness=-" in graph


def test_gameplay_with_the_panel_aspect_fills_it_without_a_blur():
    graph = render_clips._contain_on_blur("[g]crop=540:596:0:0", "[game]", 540, 596,
                                          OUT_W, OUT_H - TOP_H, "game")
    assert graph == "[g]crop=540:596:0:0,scale=1080:1190,setsar=1[game]"
    wide = render_clips._contain_on_blur("[g]crop=1516:1080:404:0", "[game]", 1516, 1080,
                                         OUT_W, OUT_H - TOP_H, "game")
    assert "gblur" in wide and "overlay=" in wide


def test_camera_shots_also_fill_the_top_panel():
    """A full-screen camera shot (no gameplay in the source): the top panel
    shows the middle of the camera frame, filling it - no padded window."""
    W, H = 1920, 1080
    lay = _lay(REGIONS["top-right corner"], [], [(0.0, 8.0, "wide")], framing="wide",
               camera_shots=[(2.0, 3.0)])
    graph = render_clips._stream_graph(W, H, OUT_W, OUT_H, TOP_H, lay, "c.cmd")
    x, y, w, h = gamelayout.cover_crop((0, 0, W, H), OUT_W, TOP_H)
    assert f"[shotsrc]crop={w}:{h}:{x}:{y},scale={OUT_W}:{TOP_H}" in graph
    assert abs(w / float(h) / (OUT_W / float(TOP_H)) - 1) < 0.02 and "pad=" not in graph


def _graph_text(graph):
    return graph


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
    for t in (0.1, 2.0, 3.6):                 # beginning, middle, end
        img = frame_at(out, t)
        assert_stacked(img, f"{case} t={t}", face_aspect(cam))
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
    for t in (0.1, 2.0, 3.6):
        img = frame_at(out, t)
        assert_stacked(img, f"auto t={t}", face_aspect(cam))
        assert_car_square(img, f"auto t={t}")


# ------------------------------------------------------------ the reported regression

# The video that produced the wrong Short: the webcam on the left edge at mid
# height. framing.detect_facecam only takes a webcam in a corner, so the clip
# was "speaker-tracked": a crop of the full frame with the webcam floating in
# it. The webcam found over the whole video now decides the layout.
SIDE_CAM = (0.0, 0.42, 0.2, 0.22)


def _side_cam_video(tmp_path, seconds=5.0):
    return make_stream_video(tmp_path / "side.mp4", SIDE_CAM, seconds=seconds,
                             car=lambda t: (0.45 + 0.08 * t, 0.3))


@needs_ffmpeg
def test_the_side_webcam_is_found_over_the_whole_video(tmp_path, fake_vision):
    src = _side_cam_video(tmp_path)
    cam = gamelayout.project_facecam(src, 5.0, tmp_path, count=12, size=(1280, 720))
    assert cam["found"], cam
    x, y, w, h = cam["region"]
    assert abs(x - SIDE_CAM[0]) < 0.03 and abs(y - SIDE_CAM[1]) < 0.03
    assert abs(w - SIDE_CAM[2]) < 0.03 and abs(h - SIDE_CAM[3]) < 0.03
    assert gamelayout.cached_facecam(tmp_path) == json.loads(json.dumps(cam))


@needs_ffmpeg
@pytest.mark.parametrize("framing_mode", ["auto", "track", "fit", "center"])
def test_a_gaming_clip_is_always_stacked_never_picture_in_picture(tmp_path, fake_vision,
                                                                  monkeypatch, framing_mode):
    src = _side_cam_video(tmp_path)
    cam = gamelayout.project_facecam(src, 5.0, tmp_path, count=12, size=(1280, 720))
    import framing

    def no_other_framing(*a, **k):
        raise AssertionError("a gaming clip never goes through the full-frame framing")
    monkeypatch.setattr(framing, "analyze", no_other_framing)
    monkeypatch.setattr(framing, "plan", no_other_framing)
    out = render_clips.render({"id": "side", "start": 0.0, "end": 4.5, "hook": "side cam"},
                              [{"word": "go", "start": 4.0, "end": 4.4}], src, 1280, 720,
                              tmp_path, "9:16", out_dir=tmp_path, framing_mode=framing_mode,
                              gaming_facecam=cam)
    meta = json.loads(out.with_suffix(".meta.json").read_text(encoding="utf-8"))
    framing_info = meta["render"]["framing"]
    assert framing_info["mode"] == "facecam" and framing_info["split"] == [0.38, 0.62]
    assert framing_info["label"] == "facecam on top, gameplay below"
    video = video_stream(out)
    assert (video["width"], video["height"]) == (OUT_W, OUT_H)
    assert video.get("sample_aspect_ratio") in ("1:1", None)
    for t in (0.1, 2.2, 3.8):                 # beginning, middle, end
        img = frame_at(out, t)
        assert_stacked(img, f"{framing_mode} t={t}", face_aspect(SIDE_CAM))
        assert_car_square(img, f"{framing_mode} t={t}")


@needs_ffmpeg
def test_the_streamer_stays_on_top_in_every_frame(tmp_path, fake_vision):
    src = _side_cam_video(tmp_path, seconds=4.0)
    cam = gamelayout.project_facecam(src, 4.0, tmp_path, count=12, size=(1280, 720))
    out = render_clips.render({"id": "every", "start": 0.0, "end": 3.5, "hook": "every frame"},
                              [], src, 1280, 720, tmp_path, "9:16", out_dir=tmp_path,
                              gaming_facecam=cam)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-vf", "scale=108:192",
                          "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                         capture_output=True, check=True).stdout
    frames = np.frombuffer(raw, np.uint8).reshape(-1, 192, 108, 3)
    assert len(frames) >= 90
    for i, small in enumerate(frames):
        top, bottom = small[:70], small[75:]          # 730 / 1920 of 192 rows = 73
        assert streamer(top).mean() > 0.95, f"frame {i}: the streamer fills the top"
        assert streamer(bottom).sum() == 0, f"frame {i}: no streamer below"


def test_a_stream_layout_without_a_webcam_never_falls_back_to_the_full_frame(tmp_path,
                                                                             monkeypatch):
    def no_cam(*a, **k):
        return {"facecam": {"found": False, "reason": "no face"}, "status": {}}
    monkeypatch.setattr(gamelayout, "analyze_clip", no_cam)
    src = tmp_path / "x.mp4"
    src.write_bytes(b"")
    with pytest.raises(render_clips.LayoutError, match="webcam was not found"):
        render_clips.render({"id": "n", "start": 0.0, "end": 2.0, "hook": "n"}, [], src,
                            1280, 720, tmp_path, "9:16", out_dir=tmp_path, layout="stream",
                            stream={})
    assert not list(tmp_path.glob("*.mp4"))[1:], "nothing exported"


def test_without_a_webcam_the_normal_framing_is_unchanged(tmp_path, monkeypatch):
    """Not gaming (no webcam found): the usual auto framing decides, as before."""
    import framing
    seen = {}

    def plan(*a, **k):
        seen["plan"] = True
        raise RuntimeError("stop after the framing decision")
    monkeypatch.setattr(framing, "analyze", lambda *a, **k: {})
    monkeypatch.setattr(framing, "plan", plan)
    src = tmp_path / "x.mp4"
    src.write_bytes(b"")
    for cam in (None, {"found": False}):
        seen.clear()
        with pytest.raises(RuntimeError, match="framing decision"):
            render_clips.render({"id": "n", "start": 0.0, "end": 2.0, "hook": "n"}, [], src,
                                1920, 1080, tmp_path, "9:16", out_dir=tmp_path,
                                gaming_facecam=cam)
        assert seen["plan"], "the auto framing still runs for non-gaming clips"


def test_a_stretched_clip_outline_gives_way_to_the_whole_video_webcam(monkeypatch):
    """The real project: one clip's detection ran the webcam down to the
    frame's bottom (a person box), which zoomed the top panel into the face.
    The webcam found over the whole video is used when the clip's face is in it."""
    import vision
    whole = {"found": True, "region": (0.0, 0.4222, 0.2, 0.2222), "method": "border",
             "face": (0.0914, 0.5157, 0.04, 0.09)}
    stretched = {"found": True, "region": (0.0, 0.4222, 0.1531, 0.5778), "method": "person",
                 "face": (0.093, 0.52, 0.04, 0.09)}
    elsewhere = {"found": True, "region": (0.75, 0.0, 0.25, 0.3), "method": "moved",
                 "face": (0.87, 0.15, 0.04, 0.09)}
    monkeypatch.setattr(vision, "load_detector", lambda directory=None: None)
    monkeypatch.setattr(gamelayout, "sample", lambda *a, **k: {"times": [], "faces": []})
    monkeypatch.setattr(gamelayout, "plan", lambda samples, d, W, H, pw, ph, fr, cam, mx: {
        "facecam": cam, "status": {}})
    for clip, expected in ((stretched, whole["region"]), (elsewhere, elsewhere["region"])):
        monkeypatch.setattr(gamelayout, "find_facecam", lambda samples, manual=None, c=clip: c)
        lay = gamelayout.analyze_clip("x.mp4", 0, 5, project_facecam=whole, size=(1920, 1080))
        assert tuple(lay["facecam"]["region"]) == tuple(expected)
        assert lay["facecam"]["face"] == clip["face"], "the clip's face places the crop"


def test_render_version_invalidates_cached_gaming_clips():
    assert render_clips.RENDER_VERSION >= 3


# ------------------------------------------------------------ whole gameplay, whole streamer

# Gameplay area of a top-right webcam (0.7, 0, 0.3, 0.4) in 1280 x 720: the
# strip left of it, x 0..883. HUD squares in its four corners and a wide
# subtitle bar across it must all reach the gameplay panel whole.
HUD = [(6, 6, 36, 36, (0, 220, 0)), (6, 684, 36, 714, (0, 220, 0)),
       (842, 6, 872, 36, (0, 220, 0)), (842, 684, 872, 714, (0, 220, 0)),
       (40, 620, 840, 650, (0, 120, 230))]             # orange subtitle bar, 800 x 30


@needs_ffmpeg
def test_subtitles_and_hud_reach_the_gameplay_panel_whole(tmp_path, fake_vision):
    cam = (0.7, 0.0, 0.3, 0.4)
    src = make_stream_video(tmp_path / "hud.mp4", cam, hud=HUD,
                            car=lambda t: (0.3 + 0.05 * t, 0.45))
    out = render_clips.render({"id": "hud", "start": 0.0, "end": 4.5, "hook": "hud"},
                              [], src, 1280, 720, tmp_path, "9:16", out_dir=tmp_path,
                              layout="stream", stream={"facecam": cam})
    area = json.loads(out.with_suffix(".meta.json").read_text(encoding="utf-8"))
    for t in (0.1, 2.2, 4.3):                 # beginning, middle, end
        img = frame_at(out, t)
        assert_stacked(img, f"hud t={t}", face_aspect(cam))
        bottom = img[TOP_H:]
        squares = blobs(green(bottom))
        assert len(squares) == 4, f"t={t}: all four HUD corners shown, found {squares}"
        sizes = [(x2 - x1, y2 - y1) for x1, y1, x2, y2 in squares]
        assert all(abs(w / float(h) - 1) < 0.12 for w, h in sizes), f"HUD square {sizes}"
        assert max(w for w, _ in sizes) - min(w for w, _ in sizes) <= 3, "same size: whole"
        bars = blobs(orange(bottom))
        assert len(bars) == 1, f"t={t}: one subtitle bar, found {bars}"
        x1, y1, x2, y2 = bars[0]
        assert abs((x2 - x1) / float(y2 - y1) / (800 / 30.0) - 1) < 0.08, \
            f"t={t}: subtitle bar whole and not stretched ({x2 - x1} x {y2 - y1})"
        assert x1 > 0 and x2 < OUT_W, "the subtitle bar is not cut at the sides"
        assert_car_square(img, f"hud t={t}")
        # the blurred background is gameplay: no streamer colour, not black
        sx = min(s[0] for s in squares)
        band = bottom[:max(1, min(s[1] for s in squares) - 8)]
        if band.shape[0] > 10:
            assert streamer(band).sum() == 0 and luma(band).mean() > 30
    assert area["render"]["stream"]["applied"]


# A webcam whose detected region starts a little above its real top (as in
# the real project), with the face close to its top edge: the inset alone
# would cut into the head; the measured edge keeps it whole and still keeps
# the white border out.
EDGE_CAM = (0.0, 0.42, 0.2, 0.22)


def _edge_video(tmp_path, face_top):
    return make_stream_video(tmp_path / "edge.mp4", EDGE_CAM, seconds=3.0, face_top=face_top,
                             car=lambda t: (0.5, 0.5))


@needs_ffmpeg
def test_measured_webcam_edge_keeps_the_head_and_drops_the_border(tmp_path):
    W, H = 1280, 720
    src = _edge_video(tmp_path, face_top=10)
    y1 = int(round(EDGE_CAM[1] * H))                     # the webcam's real top row
    region = (0.0, EDGE_CAM[1] - 3 / H, 0.2, EDGE_CAM[3] + 3 / H)  # detected 3 px too high
    cw_px = int(round(0.2 * W))
    fh = int(0.3 * int(round(0.22 * H)))
    face = ((cw_px / 2.0) / W, (y1 + 10 + fh / 2.0) / H, int(0.2 * cw_px) / W, fh / H)
    _, iy = gamelayout._insets(region, W, H)
    assert region[1] * H + iy > y1 + 10, "the plain inset would cut into the face"
    edges = gamelayout.webcam_edges(src, 0.0, 3.0, region, W, H, face)
    assert "top" in edges, edges
    assert y1 + 4 <= edges["top"] <= y1 + 10, f"inside the border, above the face: {edges}"
    x, y, w, h = gamelayout.streamer_crop(region, W, H, OUT_W, TOP_H, face, edges=edges)
    assert y <= y1 + 10 and y >= y1 + 4
    assert y + h <= (region[1] + region[3]) * H, "never outside the detected region"
    assert abs(w / float(h) / (OUT_W / float(TOP_H)) - 1) < 0.02, "no stretch"
    plain = gamelayout.streamer_crop(region, W, H, OUT_W, TOP_H, face)
    assert w >= plain[2], "more of the webcam, not a closer zoom"
    # rendered: the face whole at the top, no border
    out = render_clips.render({"id": "edge", "start": 0.0, "end": 2.5, "hook": "edge"}, [],
                              src, W, H, tmp_path, "9:16", out_dir=tmp_path, layout="stream",
                              stream={"facecam": region})
    for t in (0.1, 1.2, 2.3):
        img = frame_at(out, t)
        top = img[:TOP_H]
        ys, _ = np.nonzero(yellow(top))
        assert ys.min() > 2, f"t={t}: the top of the head is not cut"
        assert int(white(top).sum()) == 0, f"t={t}: the webcam border stays out"
        assert int(streamer(img[TOP_H:]).sum()) == 0


@needs_ffmpeg
def test_without_a_clear_edge_the_safety_inset_stays(tmp_path):
    """The region detected well inside the webcam: no edge in the band, so the
    inset is kept (never a guess that could reach outside the webcam)."""
    W, H = 1280, 720
    src = _edge_video(tmp_path, face_top=10)
    region = (0.0, EDGE_CAM[1] + 30 / H, 0.2, EDGE_CAM[3] - 30 / H)   # inside the picture
    face = (0.1, EDGE_CAM[1] + 40 / H, 0.04, 0.06)
    assert gamelayout.webcam_edges(src, 0.0, 3.0, region, W, H, face).get("top") is None


def test_edges_are_only_measured_where_the_person_would_be_cut(monkeypatch):
    def no_video(*a, **k):
        raise AssertionError("nothing to measure: the face is far from every edge")
    monkeypatch.setattr(gamelayout.subprocess, "run", no_video)
    region = (0.6, 0.0, 0.4, 0.6)
    face = (0.8, 0.3, 0.03, 0.05)              # small face in the middle of a big webcam
    assert gamelayout.webcam_edges("x.mp4", 0, 5, region, 1920, 1080, face) == {}


def test_the_innermost_clear_step_is_the_webcam_edge():
    # gameplay (95), a white border (255) rows 5-8, then the webcam (95)
    prof = np.array([95.0] * 5 + [255.0] * 4 + [95.0] * 11)
    assert gamelayout._edge_in([prof, prof], 0, 15, "max") == 8      # border -> webcam
    assert gamelayout._edge_in([prof[::-1].copy()] * 2, 0, 15, "min") == 10
    flat = np.full(20, 95.0)
    assert gamelayout._edge_in([prof, flat], 0, 15, "max") is None, "every frame must agree"
