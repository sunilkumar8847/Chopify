"""
Stage 3 of the viral-clip pipeline.

Renders scored segments to clips in a chosen aspect ratio:
  - 16:9 (default) -> landscape, full frame kept
  - 9:16           -> vertical, dynamic speaker-tracking crop (YuNet + snap-on-cut)
  - 1:1            -> square
Captions are word-by-word CapCut style, burnt in via the ffmpeg ASS engine,
with selectable style presets. Optional --tighten removes filler words and
long silences (captions are re-timed automatically). Every clip gets a PNG
poster and a .meta.json with a ready-to-post title, description and hashtags.

No external/paid APIs. ffmpeg + OpenCV only. Usage:
    python render_clips.py [workdir] [--aspect 16:9|9:16|1:1]
                           [--out DIR] [--style NAME]
                           [--tighten] [--loudnorm] [--preview]
Output directory (default ./clips) can also be set with $CHOPIFY_OUT.
"""
import sys
import os
import re
import json
import argparse
import subprocess
import math
from pathlib import Path

import branding
import tighten  # local module: filler/silence removal

# aspect -> (target_w, target_h, caption_font_size, caption_margin_v)
ASPECTS = {
    "16:9": (1920, 1080, 72, 95),
    "9:16": (1080, 1920, 88, 480),
    "1:1":  (1080, 1080, 82, 120),
}
DEFAULT_ASPECT = "16:9"
# Part of every render cache key: bump when output pixels change
# (2: square pixels, setsar=1).
RENDER_VERSION = 4      # 4: gaming Shorts: whole gameplay fitted, measured webcam edges

# Phase 4: caption safe areas as fractions of the output frame (see
# caption_geometry). 16:9 keeps its original fixed margins.
SAFE_AREAS = {
    "9:16": {"top": 0.13, "bottom": 0.25, "side": 0.13},
    "1:1": {"top": 0.08, "bottom": 0.11, "side": 0.09},
}
# Where the full-frame picture sits in "fit" framing (centre, as a fraction of
# the height): a little high on 9:16 so captions fit underneath it.
FIT_BAND_CENTER = {"9:16": 0.40, "1:1": 0.42}
LOUDNESS = {"I": -14, "TP": -1.5, "LRA": 11}   # platform loudness target
FINAL_ENCODE = {"preset": "fast", "crf": 18, "audio": "192k",
                "nvenc_preset": "p5", "cq": 19}
PREVIEW_ENCODE = {"preset": "veryfast", "crf": 26, "audio": "128k",
                  "nvenc_preset": "p3", "cq": 26}
# Video encoder: "auto" uses the NVIDIA hardware encoder when it works (about
# 6x faster here, same quality on a measured GTA clip) and libx264 otherwise.
# Set CHOPIFY_ENCODER=x264 or nvenc to force one.
_ENCODER_CACHE = {}
SHORTS_STYLE = "shorts"

# --preview drafts: small, fast, no poster/meta. Caption font/margins scale down
# proportionally from the full-size ASPECTS values (height is the anchor).
PREVIEW = {
    "16:9": (854, 480),
    "9:16": (480, 854),
    "1:1":  (480, 480),
}

# Caption presets. Colors are #RRGGBB here; build_ass accepts both hex and the
# ASS strings returned by branding.load_brand. Font size and margin are measured
# at 1080px output height, so None means "use this aspect's base value".
CAPTION_STYLES = {
    "default": {
        "font": "Arial Black", "weight": -1, "color": "#FFFFFF",
        "highlight": "#FFFF00", "emphasis_color": "#FFD400",
        "outline_color": "#000000", "uppercase": False, "words_per_cue": 3,
        "position": "bottom", "outline": 5, "shadow": 2, "background": "none",
        "background_color": "#000000", "background_opacity": 70,
        "animation": "none", "highlight_mode": "word", "emoji": False,
        "emphasis": False,
    },
    "clean": {
        "font": "Arial", "weight": 0, "color": "#FFFFFF",
        "highlight": "#FFB000", "emphasis_color": "#FFD400",
        "outline_color": "#101010", "uppercase": False, "words_per_cue": 3,
        "position": "bottom", "outline": 2, "shadow": 1, "background": "none",
        "animation": "none", "highlight_mode": "word",
    },
    "minimal": {
        "font": "Arial", "weight": 0, "color": "#FFFFFF",
        "highlight": "#D4EF83", "emphasis_color": "#FFD400",
        "outline_color": "#000000", "uppercase": False, "words_per_cue": 5,
        "position": "bottom", "outline": 8, "shadow": 0, "background": "box",
        "background_color": "#111111", "background_opacity": 65,
        "animation": "none", "highlight_mode": "word",
    },
    "bold": {
        "font": "Impact", "weight": -1, "color": "#FFFFFF",
        "highlight": "#FF7A00", "emphasis_color": "#FFD400",
        "outline_color": "#000000", "uppercase": True, "words_per_cue": 2,
        "position": "bottom", "outline": 8, "shadow": 2, "background": "none",
        "animation": "pop", "highlight_mode": "word",
    },
    "boxed": {
        "font": "Arial Black", "weight": -1, "color": "#FFFFFF",
        "highlight": "#FFFF00", "emphasis_color": "#FFD400",
        "outline_color": "#000000", "uppercase": True, "words_per_cue": 3,
        "position": "bottom", "outline": 10, "shadow": 0, "background": "box",
        "background_color": "#000000", "background_opacity": 80,
        "animation": "none", "highlight_mode": "word",
    },
    "karaoke": {
        "font": "Arial Black", "weight": -1, "color": "#FFFFFF",
        "highlight": "#FFFF00", "emphasis_color": "#FFD400",
        "outline_color": "#000000", "uppercase": False, "words_per_cue": 4,
        "position": "bottom", "outline": 5, "shadow": 2, "background": "none",
        "animation": "none", "highlight_mode": "karaoke",
    },
    "pop": {
        "font": "Impact", "weight": -1, "color": "#FFFFFF",
        "highlight": "#FF7A00", "emphasis_color": "#FFD400",
        "outline_color": "#000000", "uppercase": True, "words_per_cue": 2,
        "position": "bottom", "outline": 6, "shadow": 2, "background": "none",
        "animation": "pop", "highlight_mode": "word",
    },
    "neon": {
        "font": "Arial", "weight": 0, "color": "#FFFFFF",
        "highlight": "#00FFFF", "emphasis_color": "#00FFFF",
        "outline_color": "#00FFFF", "uppercase": True, "words_per_cue": 3,
        "position": "bottom", "outline": 3, "shadow": 0, "background": "none",
        "animation": "fade", "highlight_mode": "word",
    },
    "typewriter": {
        "font": "Courier New", "weight": 0, "color": "#FFFFFF",
        "highlight": "#00FF7F", "emphasis_color": "#FFD400",
        "outline_color": "#000000", "uppercase": False, "words_per_cue": 4,
        "position": "bottom", "outline": 3, "shadow": 1, "background": "none",
        "animation": "typewriter", "highlight_mode": "word",
    },
    "retro": {
        "font": "Georgia", "weight": 0, "color": "#FFF6D5",
        "highlight": "#FFB000", "emphasis_color": "#FFD400",
        "outline_color": "#2B1A0A", "uppercase": False, "words_per_cue": 3,
        "position": "bottom", "outline": 2, "shadow": 6, "background": "none",
        "animation": "none", "highlight_mode": "word",
    },
    "hormozi": {
        "font": "Arial Black", "weight": -1, "color": "#FFFFFF",
        "highlight": "#FF0000", "emphasis_color": "#FFD400",
        "outline_color": "#000000", "uppercase": False, "words_per_cue": 2,
        "position": "bottom", "outline": 5, "shadow": 2, "background": "none",
        "animation": "pop", "highlight_mode": "word",
    },
    "mrbeast": {
        "font": "Arial Black", "weight": -1, "color": "#FFFFFF",
        "highlight": "#00FF00", "emphasis_color": "#FFD400",
        "outline_color": "#000000", "uppercase": False, "words_per_cue": 2,
        "position": "bottom", "outline": 5, "shadow": 2, "background": "none",
        "animation": "pop", "highlight_mode": "word",
    },
    # Phase 4 default for 9:16: bold, animated active word, 3 words per cue.
    "shorts": {
        "font": "Arial Black", "weight": -1, "color": "#FFFFFF",
        "highlight": "#FFE600", "emphasis_color": "#FFE600",
        "outline_color": "#000000", "uppercase": True, "words_per_cue": 3,
        "position": "bottom", "outline": 6, "shadow": 3, "background": "none",
        "animation": "pop", "highlight_mode": "word",
    },
    "podcast": {
        "font": "Arial", "weight": 0, "color": "#FFFFFF",
        "highlight": "#FFFF00", "emphasis_color": "#FFD400",
        "outline_color": "#000000", "uppercase": False, "words_per_cue": 4,
        "position": "bottom", "outline": 3, "shadow": 1, "background": "none",
        "animation": "none", "highlight_mode": "karaoke",
    },
}
DEFAULT_STYLE = "default"
ALIGNMENTS = {"bottom": 2, "center": 5, "top": 8}

# Automatic emphasis is deliberately small and deterministic. Two words per cue
# at most, so a line never turns into a wall of colour.
POWER_WORDS = frozenset("""
secret mistake mistakes never always free proven guarantee guaranteed fastest
best worst huge massive insane crazy shocking truth nobody everyone stop start
why how million billion thousand hundred percent money cash rich broke
""".split())

EMOJI_RULES = [
    (("money", "cash", "dollar", "profit", "revenue", "rich", "paid", "pay",
      "salary", "price", "cost", "income", "sale"), "💰"),
    (("grow", "growth", "scale", "audience", "follower", "subscriber", "view"), "📈"),
    (("idea", "secret", "tip", "hack", "strategy", "plan", "trick"), "💡"),
    (("time", "hour", "minute", "day", "week", "month", "year", "deadline"), "⏰"),
    (("love", "heart", "passion"), "❤️"),
    (("fire", "amazing", "incredible", "insane", "crazy"), "🔥"),
    (("win", "success", "best", "great", "awesome", "winner"), "🏆"),
    (("mistake", "wrong", "fail", "failure", "problem", "risk", "warning"), "⚠️"),
    (("think", "brain", "learn", "knowledge", "understand"), "🧠"),
    (("work", "job", "business", "client", "customer"), "💼"),
    (("video", "camera", "record", "content", "youtube", "tiktok", "podcast"), "🎬"),
]


def default_out():
    """Output dir: --out wins, then $CHOPIFY_OUT, then ./clips (no more hardcoded C:\\clips)."""
    return Path(os.environ.get("CHOPIFY_OUT") or "clips")


def get_style(name):
    if name not in CAPTION_STYLES:
        raise SystemExit(f"Unknown caption style '{name}'. "
                         f"Choose from: {', '.join(CAPTION_STYLES)}")
    return CAPTION_STYLES[name]


def resolve_caption(style_name=DEFAULT_STYLE, brand=None, caption=None):
    """Merge preset -> brand -> project override into one concrete style."""
    style = {"weight": -1, **branding.CAPTION_DEFAULTS, **get_style(style_name)}
    if brand:
        for key in branding.CAPTION_FIELDS:
            value = brand.get(key)
            if value is not None:
                style[key] = value
    if caption:
        style.update(branding.validate_caption(caption))
    return style


def ass_style_color(value):
    """Accept #RRGGBB and the ASS strings load_brand already produces."""
    if isinstance(value, str) and re.fullmatch(r"&H[0-9a-fA-F]{6,8}&", value):
        return value
    return branding.ass_color(value)


def ass_box_color(value, opacity):
    color = ass_style_color(value)[2:-1]
    bgr = color[2:] if len(color) == 8 else color
    alpha = round((100 - opacity) * 255 / 100)
    return f"&H{alpha:02X}{bgr}&"


def _plain_word(word):
    return re.sub(r"^[^\w$€£¥]+|[^\w%$€£¥]+$", "", str(word).strip())


def is_emphasized(word):
    plain = _plain_word(word)
    if not plain:
        return False
    if re.search(r"\d", plain) or re.search(r"[$€£¥]", plain):
        return True
    if plain.isupper() and len(plain) > 2 and any(c.isalpha() for c in plain):
        return True
    return plain.lower().strip(".,!?;:'\"") in POWER_WORDS


def _emoji_for(word):
    token = re.sub(r"[^a-z0-9']", "", str(word).lower())
    if not token:
        return None
    for stems, emoji in EMOJI_RULES:
        if any(token.startswith(stem) for stem in stems):
            return emoji
    return None


def _cue_highlight(group, enabled):
    """Indexes to emphasise, at most two per cue. Forced flags always count."""
    marked = [i for i, word in enumerate(group) if word.get("emphasis") is True]
    if enabled:
        marked += [i for i, word in enumerate(group)
                   if i not in marked and is_emphasized(word["word"])]
    return set(marked[:2])


def _cue_emoji(group):
    for index, word in enumerate(group):
        emoji = _emoji_for(word["word"])
        if emoji:
            return index, emoji
    return None, None


def _motion_tag(animation):
    if animation == "pop":
        return r"\fscx135\fscy135\t(0,120,\fscx100\fscy100)"
    if animation == "bounce":
        return (r"\fscx88\fscy118\t(0,90,\fscx112\fscy88)"
                r"\t(90,210,\fscx100\fscy100)")
    if animation == "fade":
        return r"\fad(150,0)"
    return ""

WORDS_PER_LINE = 3
DET_FPS = 5
DET_W = 640
EMA_ALPHA = 0.20
JUMP_FRAC = 0.22
MARGIN_FRAC = 0.18
YUNET_URL = ("https://github.com/opencv/opencv_zoo/raw/main/models/"
             "face_detection_yunet/face_detection_yunet_2023mar.onnx")


def sanitize(text, maxlen=70):
    text = (text or "").strip().lower()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    return text[:maxlen].strip("-") or "clip"


def ffprobe_dims(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path)],
        capture_output=True, text=True, check=True).stdout.strip()
    w, h = out.split("x")[:2]
    return int(w), int(h)


def crop_for(W, H, tw, th):
    """Largest centred crop of the WxH source matching the target aspect."""
    tar = tw / float(th)
    src = W / float(H)
    if abs(src - tar) < 1e-3:
        cw, ch = W, H
    elif src > tar:                      # source wider -> crop width
        ch = H
        cw = int(round(H * tar))
    else:                                # source taller -> crop height
        cw = W
        ch = int(round(W / tar))
    cw -= cw % 2
    ch -= ch % 2
    x0 = max(0, (W - cw) // 2)
    y0 = max(0, (H - ch) // 2)
    return cw, ch, x0, y0


def _make_detector(workdir):
    """Kept for compatibility; framing.make_detector downloads atomically."""
    import framing
    return framing.make_detector(legacy=Path(workdir).parent / "yunet.onnx")


def detect_track(source, start, dur, W, workdir):
    """Low-res detection pass -> [(t_rel, center_x_source_px or None)]."""
    import cv2
    det_path = Path(workdir) / "_det.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", str(source),
         "-t", f"{dur:.3f}", "-vf", f"fps={DET_FPS},scale={DET_W}:-2",
         "-an", str(det_path)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    kind, det = _make_detector(workdir)
    cap = cv2.VideoCapture(str(det_path))
    dw = cap.get(cv2.CAP_PROP_FRAME_WIDTH) or DET_W
    dh = cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 360
    sx = W / float(dw)
    if kind == "yunet":
        det.setInputSize((int(dw), int(dh)))
    track = []
    i = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        t = i / float(DET_FPS)
        cx = None
        if kind == "yunet":
            _, faces = det.detect(frame)
            if faces is not None and len(faces):
                best = max(faces, key=lambda f: f[2] * f[3] * float(f[14]))
                cx = (best[0] + best[2] / 2.0) * sx
        else:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            faces = det.detectMultiScale(gray, 1.1, 5, minSize=(36, 36))
            if len(faces):
                x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
                cx = (x + w / 2.0) * sx
        track.append((t, cx))
        i += 1
    cap.release()
    try:
        det_path.unlink()
    except OSError:
        pass
    return track


def smooth_track(track, W, crop_w):
    half = crop_w / 2.0
    max_off = half - crop_w * MARGIN_FRAC
    jump = W * JUMP_FRAC
    known = [c for _, c in track if c is not None]
    base = sorted(known)[len(known) // 2] if known else W / 2.0
    filled = []
    last = base
    for t, c in track:
        if c is None:
            c = last
        last = c
        filled.append((t, c))
    if not filled:
        return [(0.0, min(max(base, half), W - half))]
    out = []
    c = filled[0][1]
    prev_face = filled[0][1]
    for t, face in filled:
        if abs(face - prev_face) > jump:
            c = face
        else:
            c += EMA_ALPHA * (face - c)
        if face - c > max_off:
            c = face - max_off
        elif c - face > max_off:
            c = face + max_off
        prev_face = face
        out.append((t, min(max(c, half), W - half)))
    return out


def build_sendcmd(track, crop_w, path):
    lines = []
    last = None
    for t, cx in track:
        x = int(round(cx - crop_w / 2.0))
        if last is None or abs(x - last) >= 2:
            lines.append(f"{t:.2f} crop x {x};")
            last = x
    if not lines:
        lines = ["0.0 crop x 0;"]
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def ass_time(t):
    t = max(0.0, t)
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h:d}:{m:02d}:{s:05.2f}"


def ass_escape(s):
    return s.replace("\\", "").replace("{", "(").replace("}", ")")


# ---------------------------------------------------------------- Phase 13
# Campaign branding: a logo placed by position/margin with its aspect ratio and
# transparency kept, and on-screen text (banner, intro, outro) as extra ASS
# events in the caption file. Only used when render() receives ``logo`` or
# ``overlays``; every other render is unchanged.
LOGO_POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right", "top-center",
                  "bottom-center")


def read_image_size(path):
    """(width, height) of an image file (any path, including non-ASCII)."""
    import cv2
    import numpy as np
    data = np.fromfile(str(path), dtype=np.uint8)
    image = cv2.imdecode(data, cv2.IMREAD_UNCHANGED) if data.size else None
    if image is None:
        raise ValueError(f"The logo image could not be read: {Path(path).name}")
    return int(image.shape[1]), int(image.shape[0])


def logo_box(tw, th, image_w, image_h, position="top-right", width_pct=18, margin_pct=4,
             aspect="9:16"):
    """(w, h, x, y) for a logo: aspect ratio kept, never stretched, always inside
    the frame and clear of the platform's top bar and bottom UI on 9:16."""
    if position not in LOGO_POSITIONS:
        raise ValueError("Unknown logo position.")
    if image_w <= 0 or image_h <= 0:
        raise ValueError("The logo has no size.")
    w = max(8, round(tw * float(width_pct) / 100))
    h = max(8, round(w * image_h / image_w))
    if h > th * 0.3:                                   # a tall logo: limit its height
        h = round(th * 0.3)
        w = max(8, round(h * image_w / image_h))
    w, h = min(w, tw), min(h, th)
    margin = round(min(tw, th) * float(margin_pct) / 100)
    safe = SAFE_AREAS.get(aspect) or {}
    top = max(margin, round(th * safe.get("top", 0) * 0.5))
    bottom = max(margin, round(th * safe.get("bottom", 0) * 0.5))
    x = {"left": margin, "right": tw - w - margin, "center": (tw - w) // 2}[position.split("-")[1]]
    y = top if position.startswith("top") else th - h - bottom
    return w, h, max(0, min(tw - w, x)), max(0, min(th - h, y))


def add_overlays(path, overlays, tw, th, duration, font, side, caption_margin, font_size,
                 logo_area=None):
    """Append campaign text events (banner / intro / outro) to an ASS file."""
    if not overlays:
        return []
    banner_size = max(16, round(th * 0.032))
    card_size = max(20, round(th * 0.05))
    top_margin = round(th * (SAFE_AREAS.get("9:16", {}).get("top", 0.1) * 0.6))
    if logo_area and logo_area[1] < th / 2:            # logo at the top: banner below it
        top_margin = max(top_margin, logo_area[1] + logo_area[3] + round(th * 0.015))
    styles = (
        f"Style: Banner,{font},{banner_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,"
        f"-1,0,0,0,100,100,0,0,1,3,1,8,{side},{side},{top_margin},1\n"
        f"Style: BannerLow,{font},{banner_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,"
        f"-1,0,0,0,100,100,0,0,1,3,1,2,{side},{side},"
        f"{caption_margin + round(font_size * 2.8)},1\n"
        f"Style: Card,{font},{card_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&HA0000000,"
        f"-1,0,0,0,100,100,0,0,3,4,0,5,{side},{side},0,1\n")
    text = Path(path).read_text(encoding="utf-8")
    marker = "\n\n[Events]\n"
    if marker not in text:
        raise ValueError("Caption file has no events section.")
    text = text.replace(marker, "\n" + styles.rstrip("\n") + marker, 1)
    events, placed = [], []
    for item in overlays:
        words = " ".join(str(item.get("text") or "").split())
        if not words:
            continue
        start = float(item.get("start") or 0)
        start = max(0.0, duration + start) if start < 0 else min(start, duration)
        end = item.get("end")
        end = duration if end is None else min(float(end), duration)
        if end <= start:
            continue
        style = {"banner": "Banner" if item.get("position") != "bottom" else "BannerLow"}.get(
            item.get("kind"), "Card")
        events.append(f"Dialogue: 2,{ass_time(start)},{ass_time(end)},{style},,0,0,0,,"
                      f"{ass_escape(words)}")
        placed.append({"kind": item.get("kind"), "text": words, "start": round(start, 2),
                       "end": round(end, 2), "style": style})
    Path(path).write_text(text.rstrip("\n") + "\n" + "\n".join(events) + "\n", encoding="utf-8")
    return placed


def build_ass(words, clip_start, clip_end, path, tw, th, font_size, margin_v,
              style_name=DEFAULT_STYLE, brand=None, caption=None, margin_lr=80,
              max_chars=None, placement=None):
    st = resolve_caption(style_name, brand, caption)
    color = ass_style_color(st["color"])
    highlight = ass_style_color(st["highlight"])
    emphasis = ass_style_color(st["emphasis_color"])
    outline_color = ass_style_color(st["outline_color"])
    if st["font_size"] is not None:
        font_size = max(12, round(st["font_size"] * th / 1080))
    if st["margin"] is not None:
        margin_v = max(0, round(st["margin"] * th / 1080))
    outline_px = max(0, round(st["outline"] * th / 1080))
    shadow_px = max(0, round(st["shadow"] * th / 1080))
    alignment = ALIGNMENTS[st["position"]]
    if placement:
        # Layout-driven position (stream layout: just below the facecam panel,
        # so captions never sit on the tracked subject).
        alignment, margin_v = ALIGNMENTS[placement[0]], int(placement[1])
    if st["background"] == "box":
        border_style = 3
        outline_colour = ass_box_color(st["background_color"], st["background_opacity"])
        back_colour = outline_colour
    else:
        border_style = 1
        outline_colour = outline_color
        back_colour = "&H64000000"
    sub = [w for w in words
           if not w.get("hidden") and w["end"] > clip_start and w["start"] < clip_end]
    header = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {tw}\nPlayResY: {th}\nWrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
        "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Cap,{st['font']},{font_size},{color},{color},{outline_colour},"
        f"{back_colour},{st['weight']},0,0,0,100,100,0,0,{border_style},"
        f"{outline_px},{shadow_px},{alignment},{margin_lr},{margin_lr},{margin_v},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
        "Effect, Text\n"
    )
    group_size = int(st["words_per_cue"] or WORDS_PER_LINE)
    from captions import group_words
    groups = group_words(sub, group_size, max_chars)
    animation = st["animation"]
    events = []
    for group in groups:
        emphasised = _cue_highlight(group, bool(st["emphasis"]))
        emoji_index, emoji = _cue_emoji(group) if st["emoji"] else (None, None)
        for i, word in enumerate(group):
            s0 = max(word["start"], clip_start) - clip_start
            en = min(clip_end, group[i + 1]["start"] if i + 1 < len(group)
                     else word["end"]) - clip_start
            if en <= s0:
                en = s0 + 0.12
            parts = []
            for j, item in enumerate(group):
                if animation == "typewriter" and j > i:
                    continue
                token = ass_escape(item["word"].strip())
                if st["uppercase"]:
                    token = token.upper()
                if j == emoji_index:
                    token += f" {{\\fnSegoe UI Emoji}}{emoji}{{\\fn{st['font']}}}"
                if j == i and st["highlight_mode"] != "none":
                    word_color = highlight
                elif st["highlight_mode"] == "karaoke" and j < i:
                    word_color = highlight
                elif st["highlight_mode"] != "none" and j in emphasised:
                    word_color = emphasis
                else:
                    word_color = color
                motion = _motion_tag(animation) if j == i else ""
                parts.append("{" + f"\\c{word_color}" + motion + "}" + token)
            events.append(
                f"Dialogue: 0,{ass_time(s0)},{ass_time(en)},Cap,,0,0,0,,{' '.join(parts)}")
    Path(path).write_text(header + "\n".join(events) + "\n", encoding="utf-8")


def write_meta(seg, out_path, render_info=None, extra=None):
    """Deterministic ready-to-post metadata saved as <clip>.meta.json."""
    hook = str(seg.get("hook", "clip")).replace("-", " ").strip()
    title = hook[:1].upper() + hook[1:]     # keep "GTA", names, etc.
    meta = {
        "title": f"{title} #shorts",
        "description": (f"{title} - full video on the channel.\n"
                        "#shorts #reels #fyp #viral #podcast"),
        "hashtags": ["#shorts", "#reels", "#fyp", "#viral"],
        "score": seg.get("overall"),
        "start": seg.get("start"),
        "end": seg.get("end"),
    }
    if render_info:
        meta["render"] = render_info
    if extra:
        meta.update(extra)
    Path(out_path).with_suffix(".meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return Path(out_path).with_suffix(".meta.json")


CAPTION_OPTION_MAP = {
    "words_per_cue": "words_per_cue",
    "uppercase": "uppercase",
    "caption_position": "position",
    "caption_animation": "animation",
    "caption_background": "background",
    "caption_outline": "outline",
    "caption_shadow": "shadow",
    "emoji": "emoji",
    "emphasis": "emphasis",
    "caption_font": "font",
    "caption_color": "color",
    "caption_highlight": "highlight",
    "caption_emphasis_color": "emphasis_color",
}


def add_caption_arguments(ap):
    """Add the shared caption flags to chopify.py and render_clips.py."""
    ap.add_argument("--caption-json", dest="caption_json", metavar="PATH",
                    help="load a full caption style JSON object")
    ap.add_argument("--words-per-cue", dest="words_per_cue", type=int, metavar="N",
                    help="words shown together in each caption cue (1-8)")
    ap.add_argument("--uppercase", action=argparse.BooleanOptionalAction, default=None,
                    help="force captions to uppercase (or --no-uppercase)")
    ap.add_argument("--caption-position", dest="caption_position",
                    choices=["bottom", "center", "top"], default=None)
    ap.add_argument("--caption-animation", dest="caption_animation",
                    choices=["none", "pop", "bounce", "fade", "typewriter"],
                    default=None, help="motion for the active word")
    ap.add_argument("--caption-background", dest="caption_background",
                    choices=["none", "box"], default=None,
                    help="draw a background box behind each cue")
    ap.add_argument("--caption-outline", dest="caption_outline", type=int,
                    metavar="N", help="outline width at 1080px height (0-12)")
    ap.add_argument("--caption-shadow", dest="caption_shadow", type=int,
                    metavar="N", help="shadow depth at 1080px height (0-12)")
    ap.add_argument("--emoji", action=argparse.BooleanOptionalAction, default=None,
                    help="add one relevant emoji per cue (or --no-emoji)")
    ap.add_argument("--emphasis", action=argparse.BooleanOptionalAction, default=None,
                    help="emphasise numbers, money and power words (or --no-emphasis)")
    ap.add_argument("--caption-font", dest="caption_font", metavar="FAMILY")
    ap.add_argument("--caption-color", dest="caption_color", metavar="#RRGGBB")
    ap.add_argument("--caption-highlight", dest="caption_highlight", metavar="#RRGGBB")
    ap.add_argument("--caption-emphasis-color", dest="caption_emphasis_color",
                    metavar="#RRGGBB")


def caption_from_args(args):
    """Build and validate a caption override from shared CLI flags."""
    supplied = getattr(args, "caption_json", None) is not None
    caption = {}
    path = getattr(args, "caption_json", None)
    if path:
        try:
            raw = Path(path).read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise ValueError(f"Could not read caption JSON: {exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Caption JSON is invalid: {exc}") from exc
        caption.update(branding.validate_caption(data))
    for dest, key in CAPTION_OPTION_MAP.items():
        value = getattr(args, dest, None)
        if value is not None:
            caption[key] = value
            supplied = True
    return branding.validate_caption(caption) if supplied else None


def _even(value):
    value = int(round(value))
    return max(2, value - value % 2)


def caption_geometry(aspect, tw, th, position, margin_v):
    """(margin_v, side_margin) keeping captions inside the platform safe area.

    9:16 (Shorts/Reels/TikTok): the bottom ~22% holds the title, channel and
    music line, the right edge holds the like/comment/share buttons and the
    top ~10% the search bar, so captions sit at 75% height with wide sides.
    """
    safe = SAFE_AREAS.get(aspect)
    if not safe:
        return margin_v, 80
    if position == "top":
        margin = round(safe["top"] * th)
    elif position == "center":
        margin = 0
    else:
        margin = round(safe["bottom"] * th)
    return margin, round(safe["side"] * tw)


def line_chars(aspect, tw, side, style, font_size, th):
    """Characters that fit on one caption line (vertical/square only).

    A rough width model for bold sans fonts; uppercase is wider. 16:9 has room
    for the full cue, so it returns None and keeps the original grouping.
    """
    if aspect not in SAFE_AREAS:
        return None
    size = style.get("font_size")
    size = max(12, round(size * th / 1080)) if size is not None else font_size
    per_char = size * (0.66 if style.get("uppercase") else 0.56)
    return max(8, int((tw - 2 * side) / per_char))


def pick_encoder():
    """"nvenc" or "x264" (cached; a tiny test encode decides "auto")."""
    wanted = (os.environ.get("CHOPIFY_ENCODER") or "auto").strip().lower()
    if wanted in ("x264", "libx264"):
        return "x264"
    if "result" not in _ENCODER_CACHE:
        try:
            subprocess.run(
                ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                 "color=c=black:s=256x256:d=0.2", "-c:v", "h264_nvenc",
                 "-f", "null", "-"],
                check=True, capture_output=True, timeout=30)
            _ENCODER_CACHE["result"] = "nvenc"
        except (OSError, subprocess.SubprocessError):
            _ENCODER_CACHE["result"] = "x264"
    return _ENCODER_CACHE["result"]


def video_codec_args(encoder, quality):
    if encoder == "nvenc":
        return ["-c:v", "h264_nvenc", "-preset", quality["nvenc_preset"],
                "-tune", "hq", "-rc", "vbr", "-cq", str(quality["cq"]),
                "-b:v", "0", "-profile:v", "high", "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", quality["preset"],
            "-crf", str(quality["crf"]), "-profile:v", "high",
            "-pix_fmt", "yuv420p"]


def probe_media(path):
    """{"fps", "has_audio"} for a source file (best effort)."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,avg_frame_rate", "-of", "json", str(path)],
            capture_output=True, text=True, check=True).stdout
        streams = json.loads(out).get("streams", [])
    except (OSError, TypeError, ValueError, subprocess.CalledProcessError):
        return {"fps": None, "has_audio": True}
    fps = None
    for stream in streams:
        if stream.get("codec_type") == "video":
            num, _, den = str(stream.get("avg_frame_rate", "0/1")).partition("/")
            try:
                fps = float(num) / float(den or 1)
            except (ValueError, ZeroDivisionError):
                fps = None
            break
    return {"fps": fps if fps and fps > 0 else None,
            "has_audio": any(s.get("codec_type") == "audio" for s in streams)}


def measure_loudness(path, start, duration):
    """First loudnorm pass: measured values, or None if unusable/silent."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-ss", f"{start:.3f}", "-i", str(path),
             "-t", f"{duration:.3f}", "-vn", "-af",
             f"loudnorm=I={LOUDNESS['I']}:TP={LOUDNESS['TP']}:LRA={LOUDNESS['LRA']}"
             ":print_format=json", "-f", "null", "-"],
            capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    text = result.stderr
    begin, end = text.rfind("{"), text.rfind("}")
    if begin < 0 or end < begin:
        return None
    try:
        data = json.loads(text[begin:end + 1])
        values = {key: float(data[key]) for key in (
            "input_i", "input_tp", "input_lra", "input_thresh", "target_offset")}
    except (ValueError, KeyError, TypeError):
        return None
    if not all(math.isfinite(v) for v in values.values()) or values["input_i"] < -70:
        return None                        # silence: nothing to normalize
    return values


def loudnorm_filter(measured):
    """Second loudnorm pass (linear, so dynamics are kept) or the one-pass filter."""
    base = f"loudnorm=I={LOUDNESS['I']}:TP={LOUDNESS['TP']}:LRA={LOUDNESS['LRA']}"
    if not measured:
        return base
    return (base + f":measured_I={measured['input_i']:.2f}"
            f":measured_TP={measured['input_tp']:.2f}"
            f":measured_LRA={measured['input_lra']:.2f}"
            f":measured_thresh={measured['input_thresh']:.2f}"
            f":offset={measured['target_offset']:.2f}:linear=true")


class DurationError(ValueError):
    """The finished clip's measured duration is outside the story limits."""


class LayoutError(ValueError):
    """A gaming layout was asked for but the streamer webcam was not found:
    nothing is rendered (never a full frame with the webcam floating in it)."""


def check_story_duration(check, limits):
    """Raise DurationError when the measured duration in a verify_output
    report is outside ``limits`` (min_s, max_s); exact, no tolerance."""
    if not limits or check.get("duration") is None:
        return None
    low, high = limits
    actual = float(check["duration"])
    if low and actual < float(low) - 1e-6:
        raise DurationError(f"Rendered story clip is {actual:.2f}s, under the "
                            f"{float(low):g}s minimum; not exported, needs review.")
    if high and actual > float(high) + 1e-6:
        raise DurationError(f"Rendered story clip is {actual:.2f}s, over the "
                            f"{float(high):g}s limit; not exported, needs review.")
    return None


def verify_output(path, width, height, duration, expect_audio=True, tolerance=0.35):
    """ffprobe the finished clip; returns {"ok": bool, "problems": [...], ...}."""
    report = {"ok": False, "problems": []}
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration:stream=codec_type,codec_name,width,height,pix_fmt,"
             "sample_rate,channels", "-of", "json", str(path)],
            capture_output=True, text=True, check=True).stdout
        data = json.loads(out)
    except (OSError, subprocess.CalledProcessError) as exc:
        report["problems"].append(f"ffprobe failed: {exc}")
        return report
    except (TypeError, ValueError):
        # ffprobe ran but printed nothing readable: cannot judge, do not fail
        return {"ok": None, "problems": [], "unchecked": True}
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    actual = float((data.get("format") or {}).get("duration") or 0)
    report.update(duration=round(actual, 3), width=video and video.get("width"),
                  height=video and video.get("height"),
                  video_codec=video and video.get("codec_name"),
                  audio_codec=audio and audio.get("codec_name"),
                  sample_rate=audio and int(audio.get("sample_rate") or 0))
    if video is None:
        report["problems"].append("no video stream")
    elif (video.get("width"), video.get("height")) != (width, height):
        report["problems"].append(
            f"size {video.get('width')}x{video.get('height')}, expected {width}x{height}")
    if expect_audio and audio is None:
        report["problems"].append("no audio stream")
    if abs(actual - duration) > tolerance:
        report["problems"].append(
            f"duration {actual:.2f}s, expected {duration:.2f}s")
    report["ok"] = not report["problems"]
    return report


def active_area(H, bars):
    """(top_px, height_px) of the picture without letterbox bars."""
    top, bottom = bars or (0.0, 0.0)
    if not top and not bottom:
        return 0, H
    top_px = _even(top * H) if top else 0
    height = _even(H - top_px - (bottom * H))
    return top_px, height


def _fit_graph(src_label, out_label, W, H, tw, th, band_center, bars=None):
    """Whole frame scaled to the output width over a blurred, dimmed fill."""
    bw, bh = _even(tw / 8), _even(th / 8)
    top_px, active_h = active_area(H, bars)
    fg_h = _even(tw * active_h / float(W))
    y = max(0, min(th - fg_h, _even(th * band_center - fg_h / 2)))
    trim = f"crop={W}:{active_h}:0:{top_px}," if active_h != H else ""
    return (f"{src_label}{trim}split=2[fitbg][fitfg];"
            f"[fitbg]scale={bw}:{bh}:force_original_aspect_ratio=increase,"
            f"crop={bw}:{bh},gblur=sigma=4,scale={tw}:{th},"
            f"eq=brightness=-0.10:saturation=1.15[fitblur];"
            f"[fitfg]scale={tw}:{fg_h}[fitfront];"
            f"[fitblur][fitfront]overlay=0:{y}{out_label}")


GAME_FIT_TOLERANCE = 0.02  # aspect this close to the panel's: fill it directly
GAME_BG_BLUR = 18          # sigma of the background copy (at 1/4 size)
GAME_BG_DIM = -0.12        # brightness of the background copy


def contain_box(sw, sh, tw, th):
    """(x, y, w, h) of an sw x sh picture fitted (contain) and centred in
    tw x th: aspect kept, nothing cut off, even sizes."""
    s = min(tw / float(sw), th / float(sh))
    fw, fh = min(tw, _even(sw * s)), min(th, _even(sh * s))
    return (tw - fw) // 4 * 2, (th - fh) // 4 * 2, fw, fh


def _contain_on_blur(src, out_label, sw, sh, tw, th, tag):
    """``src`` (a filter chain giving an sw x sh picture) fitted whole and
    centred in tw x th over an enlarged, blurred, darker copy of itself.
    A picture with (nearly) the panel's aspect fills it directly."""
    if abs(sw / float(sh) / (tw / float(th)) - 1) <= GAME_FIT_TOLERANCE:
        return f"{src},scale={tw}:{th},setsar=1{out_label}"
    x, y, fw, fh = contain_box(sw, sh, tw, th)
    bw, bh = _even(tw / 4), _even(th / 4)
    return (f"{src},split=2[{tag}bg][{tag}fg];"
            f"[{tag}bg]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},"
            f"gblur=sigma={GAME_BG_BLUR / 4:.1f},scale={tw}:{th},"
            f"eq=brightness={GAME_BG_DIM}:saturation=0.9,setsar=1[{tag}blur];"
            f"[{tag}fg]scale={fw}:{fh},setsar=1[{tag}front];"
            f"[{tag}blur][{tag}front]overlay={x}:{y}{out_label}")


def _track_graph(src_label, out_label, cmd_name, cw, ch, x, y0, tw, th):
    return (f"{src_label}sendcmd=f={cmd_name},crop@track={cw}:{ch}:{x}:{y0},"
            f"scale={tw}:{th}{out_label}")


STREAM_BG = "0x0b0d12"      # leftover space around the webcam (dark, not black)
STREAM_BG_YUV = "y=18:u=129:v=126"


def _measure_webcam(lay, source, start, duration, W, H):
    """Add the webcam's measured edges (gamelayout.webcam_edges) to the layout
    so the top panel keeps the whole head and shoulders. Never fails a render."""
    cam = lay.get("facecam") or {}
    if not cam.get("found") or cam.get("edges") is not None:
        return
    import gamelayout
    try:
        cam["edges"] = gamelayout.webcam_edges(source, start, duration, cam["region"], W, H,
                                               cam.get("face"))
    except Exception as exc:        # noqa: BLE001 - the safety inset is used instead
        print(f"  webcam edges not measured ({exc}); the safety inset is used", flush=True)
        cam["edges"] = {}


def _stream_graph(W, H, tw, th, top_h, lay, cmd_name):
    """Streamer on top, gameplay below ([base]); see gamelayout.py.

    The two panels never share source pixels. Top (rows 0..top_h-1): a crop
    with the panel's aspect from inside the webcam region
    (gamelayout.streamer_crop: its measured edges where the person reaches
    them), filling the whole panel, placed on the face. Bottom (the rest):
    the whole gameplay area (the part of the frame beside, above or below
    the webcam: gamelayout.gameplay_area), fitted whole and centred so its
    subtitles and HUD stay visible, over an enlarged, blurred, darker copy of
    that same area (_contain_on_blur); it fills the panel directly when its
    aspect matches. Neither is stretched, and no webcam pixel reaches the
    gameplay panel, not even its background. During full-screen camera
    shots (no gameplay in the source) the top shows the middle of the camera
    frame and the bottom stays dark, so the streamer still appears once.
    Every crop is in source pixels and inside the source."""
    import gamelayout
    bottom_h = th - top_h
    region = lay["facecam"]["region"]
    rx, ry, rw, rh = gamelayout.streamer_crop(region, W, H, tw, top_h,
                                              lay["facecam"].get("face"),
                                              edges=lay["facecam"].get("edges"))
    bars = lay.get("bars") or (0.0, 0.0)
    area = lay.get("gameplay_area") or gamelayout.gameplay_area(region, W, H, tw, bottom_h, bars)
    ax, ay, aw, ah = area["box"]
    bw, bh = _even(tw / 8), _even(top_h / 8)
    shots = lay.get("camera_shots") or []
    outputs = ["camsrc", "gamesrc"] + (["shotsrc", "shotbg"] if shots else [])
    graph = [f"[0:v]split={len(outputs)}" + "".join(f"[{o}]" for o in outputs)]
    # top: only webcam pixels, filling the whole panel (gamelayout.streamer_crop)
    graph.append(f"[camsrc]crop={rw}:{rh}:{rx}:{ry},scale={tw}:{top_h},setsar=1[camtop]")
    # bottom: the whole gameplay area (subtitles, HUD), fitted, never cropped
    graph.append(_contain_on_blur(f"[gamesrc]crop={aw}:{ah}:{ax}:{ay}", "[game]",
                                  aw, ah, tw, bottom_h, "game"))
    hidden = lay.get("facecam_hidden") or []
    if hidden:
        # The source shows no webcam here: a dim blur instead of a wrong picture.
        enable = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in hidden)
        graph.append("[camtop]split=2[camvis][camhide]")
        graph.append(f"[camhide]scale={bw}:{bh},gblur=sigma=6,scale={tw}:{top_h},"
                     f"eq=brightness=-0.3:saturation=0.5[camdim]")
        graph.append(f"[camvis][camdim]overlay=0:0:enable='{enable}'[camtopx]")
        top, bottom = "[camtopx]", "[game]"
    else:
        top, bottom = "[camtop]", "[game]"
    if shots:
        enable = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in shots)
        sx, sy, sw, sh = gamelayout.cover_crop((0, 0, W, H), tw, top_h)
        graph.append(f"[shotsrc]crop={sw}:{sh}:{sx}:{sy},scale={tw}:{top_h},setsar=1[shottop]")
        graph.append(f"[shotbg]scale={_even(tw / 8)}:{_even(bottom_h / 8)},lutyuv={STREAM_BG_YUV},"
                     f"scale={tw}:{bottom_h},setsar=1[shotbottom]")
        graph.append(f"{top}[shottop]overlay=0:0:enable='{enable}'[topfinal]")
        graph.append(f"[game][shotbottom]overlay=0:0:enable='{enable}'[gamefinal]")
        top, bottom = "[topfinal]", "[gamefinal]"
    graph.append(f"{top}{bottom}vstack=inputs=2[base]")
    return ";".join(graph)


def decode_check(path, timeout=900):
    """Decode every frame of a finished clip; [] or a list of problems."""
    try:
        result = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(path),
                                 "-f", "null", "-"], capture_output=True, text=True,
                                timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"full decode failed to run: {exc}"]
    errors = [line for line in (result.stderr or "").splitlines() if line.strip()]
    if result.returncode != 0:
        return [f"full decode failed: {' '.join(errors[-3:])[:300]}"]
    return [f"decode errors: {' '.join(errors[:3])[:300]}"] if errors else []


def unused_name(path):
    """``path`` or, when a clip of that name exists, ``name-2``, ``name-3``...
    Earlier renders are never overwritten."""
    path = Path(path)
    if not path.exists():
        return path
    tail = ".preview.mp4" if path.name.endswith(".preview.mp4") else path.suffix
    stem = path.name[:-len(tail)]
    n = 2
    while (path.parent / f"{stem}-{n}{tail}").exists():
        n += 1
    return path.parent / f"{stem}-{n}{tail}"


def render(seg, words, source, W, H, workdir, aspect, out_dir=None, style=DEFAULT_STYLE,
           do_tighten=False, loudnorm=False, preview=False, brand=None,
           layout="single", centers=(0.25, 0.75), caption=None,
           source_offset=0.0, framing_mode="auto", logo=None, overlays=None, size=None,
           extra_meta=None, stream=None, duration_limits=None, gaming_facecam=None):
    """Render one clip. ``duration_limits`` (min_s, max_s): the finished
    file's own measured duration must lie inside them (story projects),
    otherwise nothing is exported and DurationError is raised.
    ``gaming_facecam``: the streamer webcam found over the whole video
    (gamelayout.project_facecam). When it is found, a vertical clip is always
    the stacked gaming layout (streamer on top, gameplay below), never a
    crop of the full frame with the webcam floating over the gameplay."""
    import framing
    import hinglish
    from captions import write_srt
    # Output-language policy: captions, SRT, file name and metadata are
    # Roman script. Callers normally pass converted display words already
    # (projects.py); this gate catches every other path.
    if any(hinglish.has_devanagari(w.get("word")) or hinglish.has_foreign(w.get("word"))
           for w in words):
        words = hinglish.Converter().convert_words(words)
    if hinglish.has_devanagari(seg.get("hook")):
        seg = {**seg, "hook_original": seg["hook"],
               "hook": hinglish.romanize(seg["hook"])}
    out_dir = (Path(out_dir) if out_dir else default_out()).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    source = Path(source).resolve()
    if (aspect == "9:16" and style == DEFAULT_STYLE and not brand and not caption):
        style = SHORTS_STYLE            # animated, safe-area captions for Shorts
    resolved = resolve_caption(style, brand, caption)
    if layout not in {"single", "split", "stream"} or (
            layout in ("split", "stream") and aspect != "9:16"):
        raise ValueError("Split-screen requires vertical 9:16 output.")
    if len(centers) != 2 or any(not math.isfinite(v) or not 0 <= v <= 1 for v in centers):
        raise ValueError("Speaker centers must be between 0 and 1.")
    if framing_mode not in framing.MODES:
        raise ValueError("Framing must be auto, track, center or fit.")
    full_w, full_h, font_size, margin_v = ASPECTS[aspect]
    if preview:
        # fast 480p-class draft: smaller frame, smaller captions, no poster/meta
        tw, th = PREVIEW[aspect]
        scale = th / float(full_h)
        font_size = max(12, round(font_size * scale))
        margin_v = max(10, round(margin_v * scale))
    else:
        tw, th = full_w, full_h
    if size and not preview:
        # Campaign resolution (same aspect ratio): captions scale with the height.
        tw, th = int(size[0]), int(size[1])
        scale = th / float(full_h)
        font_size = max(12, round(font_size * scale))
        margin_v = max(10, round(margin_v * scale))
    start = float(seg["start"])
    end = float(seg["end"])
    dur = end - start
    offset = float(source_offset)
    if not math.isfinite(offset) or offset < 0:
        raise ValueError("Source offset must be a finite nonnegative number.")
    if not math.isfinite(start) or not math.isfinite(end) or start < 0 or dur <= 0:
        raise ValueError("Invalid clip start/end times.")
    if start < offset - 1e-9:
        raise ValueError("Clip start precedes its source section.")
    local_start = max(0.0, start - offset)
    cw, ch, x0, y0 = crop_for(W, H, tw, th)
    # Per-clip temporary names: two renders into one folder never collide.
    tag = sanitize(str(seg.get("id") or seg.get("hook") or "clip"), 40)
    ass_name, cmd_name = f"_caption-{tag}.ass", f"_crop-{tag}.cmd"

    cap_words = words
    render_src = source
    if do_tighten:
        keeps = tighten.plan_cuts(words, start, end)
        render_src = out_dir / f"_tight-{tag}.mp4"
        tighten.apply_cuts(source, keeps, start, render_src,
                           source_offset=offset)
        cap_words, dur = tighten.remap_words(words, start, keeps)
        print(f"  tightened: {len(keeps)} keep-ranges, "
              f"{(end - start) - dur:.1f}s removed", flush=True)
        start = 0.0
        local_start = 0.0

    # ---- framing: decide how the picture fills the output frame
    plan = {"mode": "full", "stats": {}}
    reframe = cw < W * 0.95
    stream_info = None
    stream_lay = None
    top_h = None
    if layout == "stream":
        import gamelayout
        stream = dict(stream or {})
        split = gamelayout.SPLIT_DEFAULT        # fixed 38/62 (any other value ignored)
        top_h = _even(th * split)
        stream_lay = gamelayout.analyze_clip(
            render_src, local_start, dur, framing=stream.get("framing") or "track",
            facecam_manual=stream.get("facecam"), manual_x=stream.get("gameplay_x"),
            panel=(tw, th - top_h), project_facecam=stream.get("project_facecam"),
            size=(W, H))
        stream_info = {"applied": bool(stream_lay["facecam"].get("found")),
                       "split": [round(split, 3), round(1 - split, 3)],
                       "panels": {"top": [tw, top_h], "bottom": [tw, th - top_h]},
                       **{k: stream_lay.get(k) for k in (
                           "facecam", "status", "subject", "segments", "camera_shots",
                           "facecam_hidden",
                           "crop_w", "framing", "samples", "detector", "face_detector",
                           "version")}}
        if stream_lay["facecam"].get("found"):
            plan = {"mode": "stream", "stats": {}}
        else:
            # Never fall back to the full frame: that shows the webcam
            # floating over the gameplay. Stop and say why.
            raise LayoutError("Streamer layout not rendered: the streamer webcam was not found ("
                              + str(stream_lay["facecam"].get("reason") or "unknown")
                              + "). Mark the facecam region in Studio and render again.")
    gaming_cam = (gaming_facecam if aspect == "9:16" and layout == "single"
                  and isinstance(gaming_facecam, dict) and gaming_facecam.get("found")
                  else None)
    if layout == "stream":
        pass
    elif gaming_cam:
        # A streamer webcam over gameplay: always the stacked layout, whatever
        # the framing option or where the webcam sits.
        plan = {"mode": "facecam", "stats": {"selected_by": "streamer webcam in the video"}}
    elif layout == "split":
        plan = {"mode": "split", "centers": tuple(centers), "stats": {"manual": True}}
    elif reframe:
        if framing_mode in ("center", "fit"):
            plan = framing.plan({}, dur, cw / float(W), framing_mode)
        else:
            analysis = framing.analyze(render_src, local_start, dur, workdir,
                                       legacy_model=Path(workdir).parent / "yunet.onnx")
            plan = framing.plan(analysis, dur, cw / float(W), framing_mode)
    mode = plan["mode"]
    if mode == "facecam":
        # A webcam over gameplay (auto framing): the same two separate panels
        # as the stream layout - the whole webcam on top, gameplay taken only
        # from beside/above/below it below - so the webcam is never cropped
        # and never shows up again inside the gameplay.
        import gamelayout
        top_h = _even(th * gamelayout.SPLIT_DEFAULT)
        stream_lay = gamelayout.analyze_clip(render_src, local_start, dur, framing="track",
                                             panel=(tw, th - top_h), size=(W, H),
                                             project_facecam=gaming_cam,
                                             fallback_face=plan.get("facecam"))
        if not stream_lay["facecam"].get("found"):
            raise LayoutError("Gaming layout not rendered: the streamer webcam could not be "
                              "located in this clip. Mark the facecam region in Studio.")
        plan.setdefault("stats", {}).update({
            "split": [round(top_h / float(th), 3), round(1 - top_h / float(th), 3)],
            "facecam_region": stream_lay["facecam"].get("region"),
            "facecam_method": stream_lay["facecam"].get("method"),
            "gameplay_area": stream_lay.get("gameplay_area"),
            "tracking": stream_lay.get("status", {}).get("tracking")})
    bars = (plan.get("bars") or {})
    if mode in ("track", "mixed") and any(bars.get("crop") or ()):
        # crop inside the picture, not the letterbox bars around it
        top_px, active_h = active_area(H, bars["crop"])
        cw, ch, x0, y0 = crop_for(W, active_h, tw, th)
        y0 += top_px

    # ---- captions: one consistent position inside the safe area
    margin_v, side = caption_geometry(aspect, tw, th, resolved["position"], margin_v)
    max_chars = line_chars(aspect, tw, side, resolved, font_size, th)
    placement = None
    if mode == "stream":
        placement = ("top", top_h + round(0.015 * th))
    build_ass(cap_words, start, start + dur, out_dir / ass_name,
              tw, th, font_size, margin_v, style, brand, caption, margin_lr=side,
              max_chars=max_chars, placement=placement)
    logo_area = None
    if logo:
        image_w, image_h = read_image_size(logo["path"])
        logo_area = logo_box(tw, th, image_w, image_h, logo.get("position", "top-right"),
                             logo.get("width_pct", 18), logo.get("margin_pct", 4), aspect)
    placed = add_overlays(out_dir / ass_name, overlays, tw, th, dur, resolved["font"], side,
                          margin_v, font_size, logo_area)

    # ---- picture graph -> [base]
    if mode in ("stream", "facecam"):
        _measure_webcam(stream_lay, render_src, local_start, dur, W, H)
        graph = _stream_graph(W, H, tw, th, top_h, stream_lay, cmd_name)
        if stream_lay.get("_sendcmd"):
            (out_dir / cmd_name).write_text("\n".join(stream_lay.pop("_sendcmd")) + "\n",
                                            encoding="utf-8")
        label = ("streamer on top, gameplay below" if mode == "stream"
                 else "facecam on top, gameplay below")
    elif mode == "split":
        # Keep every YUV420 panel even-sized. Older libass/ffmpeg builds can
        # crash on odd-height intermediate frames (854px drafts / 2 = 427).
        panel_h = (th // 4) * 2
        pcw, pch, _, py = crop_for(W, H, tw, panel_h)
        split_centers = plan.get("centers") or centers
        positions = [max(0, min(W - pcw, round(W * c - pcw / 2))) for c in split_centers]
        graph = (f"[0:v]split=2[a][b];[a]crop={pcw}:{pch}:{positions[0]}:{py},"
                 f"scale={tw}:{panel_h}[top];[b]crop={pcw}:{pch}:{positions[1]}:{py},"
                 f"scale={tw}:{panel_h}[bottom];[top][bottom]vstack=inputs=2,"
                 f"pad={tw}:{th}:0:0[base]")
        label = "podcast split-screen"
    elif mode in ("track", "mixed"):
        lines = framing.sendcmd_lines(plan.get("path"), cw, W)
        (out_dir / cmd_name).write_text("\n".join(lines) + "\n", encoding="utf-8")
        first = int(lines[0].split()[-1].rstrip(";")) if lines else x0
        if mode == "track":
            graph = _track_graph("[0:v]", "[base]", cmd_name, cw, ch, first, y0, tw, th)
            label = "speaker-tracked"
        else:
            windows = plan.get("segments") or []
            enable = "+".join(f"between(t,{a:.2f},{b:.2f})" for a, b in windows) or "0"
            graph = ("[0:v]split=2[mixcrop][mixfit];"
                     + _track_graph("[mixcrop]", "[tracked]", cmd_name, cw, ch, first,
                                    y0, tw, th) + ";"
                     + _fit_graph("[mixfit]", "[fitted]", W, H, tw, th,
                                  FIT_BAND_CENTER.get(aspect, 0.5),
                                  bars.get("fit")) + ";"
                     + f"[fitted][tracked]overlay=0:0:enable='{enable}'[base]")
            label = "mixed: tracked faces, full frame for wide shots"
    elif mode == "fit":
        graph = _fit_graph("[0:v]", "[base]", W, H, tw, th,
                           FIT_BAND_CENTER.get(aspect, 0.5), bars.get("fit"))
        label = "full frame on blurred fill"
    else:  # "full" (same shape) or "center"
        graph = f"[0:v]crop={cw}:{ch}:{x0}:{y0},scale={tw}:{th}[base]"
        label = "full-frame" if mode == "full" else "centre crop"
    graph += f";[base]subtitles={ass_name}"

    suffix = ".preview" if preview else ""
    prefix = sanitize(str(seg["id"])) + "-" if seg.get("id") else ""
    out = out_dir / (prefix + sanitize(seg.get("hook", "clip")) + suffix + ".mp4")
    # Encode under a temporary name and move it into place only after it is
    # verified: a render interrupted by a crash or a kill never leaves a
    # broken file that looks like a finished clip ("_" files are not final
    # clips for storage, uploads or Studio).
    final_out = unused_name(out)
    out = out_dir / ("_partial-" + final_out.name)
    try:
        out.unlink()
    except OSError:
        pass
    inputs = ["-ss", f"{local_start:.3f}", "-i", str(render_src)]
    logo_info = None
    if logo_area:
        w, h, x, y = logo_area
        timing, seconds = logo.get("timing", "whole"), float(logo.get("seconds", 5))
        window = (None if timing == "whole" else (0.0, min(dur, seconds)) if timing == "start"
                  else (max(0.0, dur - seconds), dur))
        enable = f":enable='between(t,{window[0]:.3f},{window[1]:.3f})'" if window else ""
        alpha = int(logo.get("opacity", 100))
        fade = f",colorchannelmixer=aa={alpha / 100:.2f}" if alpha < 100 else ""
        inputs += ["-i", str(logo["path"])]
        graph += (f"[captioned];[1:v]format=rgba,scale={w}:{h}:flags=lanczos{fade}[logo];"
                  f"[captioned][logo]overlay={x}:{y}:eof_action=repeat{enable},setsar=1[v]")
        logo_info = {"x": x, "y": y, "w": w, "h": h, "position": logo.get("position"),
                     "timing": timing, "window": window, "opacity": alpha,
                     "sha256": logo.get("sha256")}
    elif brand and brand.get("logo"):
        width = max(20, round(brand["logo_width"] * tw / 1920))
        inputs += ["-i", brand["logo"]]
        graph += (f"[captioned];[1:v]scale={width}:-1[logo];"
                  "[captioned][logo]overlay=W-w-24:24:eof_action=repeat,setsar=1[v]")
    else:
        # Square pixels: scaled crops can leave a non-1:1 sample aspect ratio
        # (1080x1920 then displayed as 1080x1927, not a true 9:16).
        graph += ",setsar=1[v]"
    quality = PREVIEW_ENCODE if preview else FINAL_ENCODE
    encoder = pick_encoder()
    head = ["ffmpeg", "-y"] + inputs + ["-t", f"{dur:.3f}",
                                        "-filter_complex", graph, "-map", "[v]",
                                        "-map", "0:a?"]
    tail = ["-fpsmax", "60",
            # a keyframe every 2 s: clean seeking and platform-friendly GOPs
            "-force_key_frames", "expr:gte(t,n_forced*2)",
            "-c:a", "aac", "-b:a", quality["audio"], "-ar", "48000", "-ac", "2"]
    loudness = None
    has_audio = probe_media(render_src)["has_audio"] if loudnorm else None
    if loudnorm and has_audio:
        loudness = measure_loudness(render_src, local_start, dur)
        tail += ["-af", loudnorm_filter(loudness) + ",aresample=48000"]
    tail += ["-movflags", "+faststart", str(out)]
    cmd = head + video_codec_args(encoder, quality) + tail
    print(">", " ".join(cmd), flush=True)
    try:
        try:
            subprocess.run(cmd, check=True, cwd=str(out_dir))
        except subprocess.CalledProcessError:
            if encoder != "nvenc":
                raise
            print("  Hardware encoder failed; encoding with libx264 instead.", flush=True)
            encoder = "x264"
            cmd = head + video_codec_args(encoder, quality) + tail
            subprocess.run(cmd, check=True, cwd=str(out_dir))
    except BaseException:
        # Failed or cancelled: never leave a half-written clip behind.
        for leftover in (out, out_dir / ass_name, out_dir / cmd_name):
            try:
                leftover.unlink()
            except OSError:
                pass
        raise
    write_srt(cap_words, start, start + dur, out.with_suffix(".srt"),
              group_size=resolved["words_per_cue"], max_chars=max_chars)

    for tmpf in (out_dir / ass_name, out_dir / cmd_name):
        try:
            tmpf.unlink()
        except OSError:
            pass

    if do_tighten:
        try:
            render_src.unlink()
        except OSError:
            pass

    if has_audio is None:
        has_audio = probe_media(render_src)["has_audio"]
    check = verify_output(out, tw, th, dur, expect_audio=has_audio)
    if check["ok"] is not False and not preview:
        decode = decode_check(out)
        check["decoded"] = not decode
        if decode:
            check["problems"] = check.get("problems", []) + decode
            check["ok"] = False
    length_error = None
    if check["ok"] is not False:
        try:
            check_story_duration(check, duration_limits)
        except DurationError as exc:
            length_error = str(exc)
    if check["ok"] is False or length_error:
        for leftover in (out, out.with_suffix(".srt")):
            try:
                leftover.unlink()
            except OSError:
                pass
        if check["ok"] is False:
            raise ValueError(f"Rendered clip failed its check: {'; '.join(check['problems'])}")
        raise DurationError(length_error)
    os.replace(out, final_out)
    partial_srt = out.with_suffix(".srt")
    if partial_srt.exists():
        os.replace(partial_srt, final_out.with_suffix(".srt"))
    out = final_out

    if preview:
        # drafts skip the poster and metadata - they exist to be eyeballed fast
        print(f"SAVED {out}  ({aspect} {tw}x{th} preview, {label})", flush=True)
        return out

    # poster: a representative still saved next to the clip (<clip>.png)
    poster = out.with_suffix(".png")
    subprocess.run(["ffmpeg", "-y", "-ss", f"{dur * 0.4:.2f}", "-i", str(out),
                    "-frames:v", "1", "-q:v", "2", str(poster)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    render_info = {
        "stream": stream_info,
        "framing": {"mode": mode, "label": label,
                    "face_shots": plan.get("segments") or None,
                    **(plan.get("stats") or {})},
        "loudness": ({"target_lufs": LOUDNESS["I"], "two_pass": bool(loudness),
                      "measured_lufs": loudness and round(loudness["input_i"], 1)}
                     if loudnorm and has_audio else None),
        "verified": check,
        "caption_style": style,
        "encoder": encoder,
    }
    if logo_info or placed:
        render_info.update(logo=logo_info, overlays=placed, size=[tw, th], aspect=aspect)
    meta_path = write_meta(seg, out, render_info, extra_meta)

    print(f"SAVED {out}  ({aspect} {tw}x{th}, {label})  "
          f"+ poster {poster.name} + {meta_path.name}", flush=True)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("workdir", nargs="?", default="work")
    ap.add_argument("--aspect", default=DEFAULT_ASPECT, choices=list(ASPECTS),
                    help="output aspect ratio (default 16:9)")
    ap.add_argument("--out", default=None,
                    help="output directory (default ./clips, or $CHOPIFY_OUT)")
    ap.add_argument("--style", default=DEFAULT_STYLE,
                    help="caption preset: " + ", ".join(CAPTION_STYLES))
    ap.add_argument("--tighten", action="store_true",
                    help="remove filler words (um, uh...) and long silences")
    ap.add_argument("--loudnorm", action="store_true",
                    help="normalize audio to -14 LUFS (platform standard)")
    ap.add_argument("--preview", action="store_true",
                    help="render fast 480p drafts (no poster/meta) to review "
                         "clip selection before the full render")
    ap.add_argument("--brand", help="path to reusable JSON brand preset")
    ap.add_argument("--layout", choices=["single", "split"], default="single")
    ap.add_argument("--centers", type=float, nargs=2, default=[0.25, 0.75])
    ap.add_argument("--framing", choices=["auto", "track", "center", "fit"],
                    default="auto", help="vertical/square framing (default auto)")
    add_caption_arguments(ap)
    args = ap.parse_args()
    from branding import load_brand
    brand = load_brand(args.brand) if args.brand else None
    try:
        caption = caption_from_args(args)
    except ValueError as exc:
        raise SystemExit(f"Caption: {exc}")

    workdir = Path(args.workdir).resolve()
    out_dir = (Path(args.out) if args.out else default_out()).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    transcript = json.loads((workdir / "transcript.json").read_text(encoding="utf-8-sig"))
    segments = json.loads((workdir / "segments.json").read_text(encoding="utf-8-sig"))
    words = transcript["words"]

    source = Path(transcript["video"])
    if not source.exists():
        cands = sorted(workdir.glob("source.*"))
        source = cands[0] if cands else source
    source = source.resolve()

    W, H = ffprobe_dims(source)
    print(f"Source {source} {W}x{H}; {len(segments)} clips -> {args.aspect} "
          f"(style={args.style}, tighten={args.tighten}) -> {out_dir}", flush=True)

    saved = []
    failed = 0
    for i, seg in enumerate(segments, 1):
        print(f"--- Clip {i}/{len(segments)}: "
              f"{seg.get('hook', '')[:60]!r} (overall {seg.get('overall')}) ---",
              flush=True)
        try:
            saved.append(str(render({**seg, "id": f"{i:03}"}, words, source, W, H, workdir, args.aspect,
                                    out_dir=out_dir, style=args.style,
                                    do_tighten=args.tighten, loudnorm=args.loudnorm,
                                    preview=args.preview, brand=brand,
                                    layout=args.layout, centers=args.centers,
                                    caption=caption, framing_mode=args.framing)))
        except (subprocess.CalledProcessError, ValueError) as e:
            print(f"ERROR rendering clip {i}: {e}", flush=True)
            failed += 1

    print("RENDERED", len(saved), "clips:", flush=True)
    for s in saved:
        print("  ", s, flush=True)
    if failed:
        raise SystemExit(1)


def stream_still(source, t, W, H, stream, out_png, window=4.0):
    """One composed frame of the streamer/gameplay layout at source time ``t``
    (for the Studio preview). Returns the layout analysis of the window."""
    import gamelayout
    stream = dict(stream or {})
    tw, th = ASPECTS["9:16"][:2]
    top_h = _even(th * gamelayout.SPLIT_DEFAULT)         # fixed 38/62
    start = max(0.0, float(t) - window / 2)
    lay = gamelayout.analyze_clip(source, start, window, framing=stream.get("framing") or "track",
                                  facecam_manual=stream.get("facecam"),
                                  manual_x=stream.get("gameplay_x"), panel=(tw, th - top_h),
                                  project_facecam=stream.get("project_facecam"), size=(W, H))
    if not lay["facecam"].get("found"):
        return lay
    out_png = Path(out_png)
    cmd_name = "_still-crop.cmd"
    _measure_webcam(lay, source, start, window, W, H)
    graph = _stream_graph(W, H, tw, th, top_h, lay, cmd_name)
    lines = lay.pop("_sendcmd", None)
    if lines:
        (out_png.parent / cmd_name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-nostdin", "-ss", f"{start:.3f}",
                        "-i", str(source), "-t", f"{window:.3f}", "-filter_complex",
                        graph + ";[base]setsar=1[v]", "-map", "[v]",
                        "-ss", f"{float(t) - start:.3f}", "-frames:v", "1", out_png.name],
                       check=True, cwd=str(out_png.parent), capture_output=True)
    finally:
        try:
            (out_png.parent / cmd_name).unlink()
        except OSError:
            pass
    return lay


if __name__ == "__main__":
    main()
