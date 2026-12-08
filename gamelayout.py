"""Streamer / gameplay split screen for gaming clips (layout "stream").

Output (vertical 1080x1920): the streamer's facecam in the top panel (38 % by
default), the gameplay in the bottom panel (62 %). The positions never swap.
The two panels never share source pixels: the top shows the whole webcam
region (fitted, on a dark background), the bottom a crop taken only from the
part of the frame beside, above or below the webcam (gameplay_area), so the
streamer cannot appear twice and nothing has to be painted over.

Everything here is measured, never assumed:

* Sampling - one low-resolution pass over the clip (5 frames per second,
  640 px wide) runs the YuNet face detector and the NanoDet object detector
  (vision.py) on every sampled frame and measures scene cuts and letterbox
  bars.
* Facecam - the webcam is the small face that stays at the same place
  (outside the middle of the frame) in most sampled frames. Its region is the
  detected "person" box around that face (cut-out webcams have no rectangle),
  else a box grown from the face; a rectangular webcam border is snapped to
  when one is visible in the median frame. A manual region (project setting)
  always wins. The region is fixed for the whole clip: no flicker. Frames
  where the editor cut to a full-screen camera shot (a large face) are
  recorded as camera shots.
* Tracking - detections of people and vehicles outside the facecam become
  tracks (IoU / distance association with constant-velocity prediction, the
  SORT idea without a Kalman filter). One primary subject is chosen: central,
  large, confident, and sticky - another track must be clearly better for a
  second to take over; a person entering a vehicle hands over to the vehicle.
  A lost subject is predicted for up to a second and can be reacquired (same
  track) for two seconds; after that the stretch is uncertain (see Crop).
* Crop - a fixed zoom (the largest crop with the gameplay panel's aspect that
  fits in the gameplay area) that moves horizontally inside that area: it
  leads the subject in its direction of travel, keeps safe margins (the
  subject box never touches the crop edge), eases and is speed limited, and
  snaps on scene cuts. When the subject is unknown, too big for the crop, or
  the tracking is uncertain, the plan marks that stretch "wide" (the tracking
  status in the clip metadata says so) and the crop holds its previous
  position - it never makes a tight guess and never switches to the whole
  frame, which would bring the webcam into the gameplay panel. Only the
  "wide" framing setting shows the whole gameplay area (fitted, on a blurred
  copy of itself).

Labels are the detector's classes ("car", "person"...). Nothing here claims a
detection is "the player": the primary subject is described as the tracked
subject. COCO has no helicopter class; see vision.py.

Coordinates are normalized (0..1 of the source width/height) so the planning
is pure and testable without video.
"""
import math
import os
import subprocess
from pathlib import Path

VERSION = 2                 # 2: gameplay area, wider border snap (facecam cache)
SAMPLE_FPS = 5
DET_W = 640
SPLIT_DEFAULT = 0.38
SPLIT_RANGE = (0.25, 0.5)
FRAMING = ("track", "wide", "manual")

CAM_FACE_MAX_W = 0.16       # a webcam face is small ...
CAM_SHOT_FACE_W = 0.18      # ... a face this wide is a full-screen camera shot
CAM_MIN_SHARE = 0.35        # the webcam face is at its place in this share of frames
CAM_CLUSTER = 0.05          # same place = within this distance
CAM_CENTER_BOX = (0.3, 0.7)  # a "webcam" in the middle of the frame is not one
CAM_EDGE_SNAP = 0.06        # a region this close to the frame edge reaches it

MIN_BOX_W = 0.03            # smaller detections are ignored as subjects
MAX_BOX_W = 0.85            # wider ones are the camera shot or a false hit
MATCH_IOU = 0.15
MATCH_DIST = 0.08
PREDICT_MAX = 1.0           # seconds a lost subject keeps being predicted
REACQUIRE_MAX = 2.0         # seconds it can come back as the same subject
SWITCH_RATIO = 1.8          # another subject must score this much higher ...
SWITCH_HOLD = 1.0           # ... for this long to take over
LEAD_SECONDS = 0.4          # look ahead in the direction of travel
LEAD_MAX = 0.15             # of the crop width
SAFE_MARGIN = 0.08          # of the crop width, between subject and crop edge
DEADZONE = 0.10             # of the crop width
EASE = 0.35
MAX_SPEED = 1.2             # crop widths per second
MIN_TRACK_RUN = 3.0         # shorter tracked stretches use the wide view
MAX_GAP_HOLD = 1.6          # shorter uncertain gaps keep the tracked view
MAX_BIG_HOLD = 0.6          # a subject too big for this long is detection jitter
MIN_CAMSHOT = 0.6


# --------------------------------------------------------------- sampling

def probe_size(source):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                          "-show_entries", "stream=width,height", "-of", "csv=p=0",
                          str(source)], capture_output=True, text=True, check=True).stdout
    w, h = out.strip().splitlines()[0].split(",")[:2]
    return int(w), int(h)


def _even(v):
    v = int(round(v))
    return max(2, v - v % 2)


def read_frames(source, start, duration, fps=SAMPLE_FPS, width=DET_W, size=None):
    """Yield (t, bgr frame) sampled from [start, start + duration)."""
    import numpy as np
    W, H = size or probe_size(source)
    w, h = _even(width), _even(width * H / float(W))
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{start:.3f}", "-i", str(source),
           "-t", f"{duration:.3f}", "-vf", f"fps={fps},scale={w}:{h}", "-an",
           "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    frame_bytes = w * h * 3
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        index = 0
        while True:
            data = proc.stdout.read(frame_bytes)
            if len(data) < frame_bytes:
                break
            yield index / float(fps), np.frombuffer(data, np.uint8).reshape(h, w, 3)
            index += 1
    finally:
        proc.stdout.close()
        proc.kill()
        proc.wait()


def face_detector():
    """("yunet"|"haar", detector) - the same face model framing.py uses."""
    import framing
    return framing.make_detector()


def faces_in(kind, detector, frame):
    import cv2
    h, w = frame.shape[:2]
    found = []
    if kind == "yunet":
        detector.setInputSize((w, h))
        _, raw = detector.detect(frame)
        for row in (raw if raw is not None else []):
            found.append((float((row[0] + row[2] / 2) / w), float((row[1] + row[3] / 2) / h),
                          float(row[2] / w), float(row[3] / h), float(row[14])))
    else:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        for x, y, fw, fh in detector.detectMultiScale(gray, 1.1, 5, minSize=(24, 24)):
            found.append((float((x + fw / 2) / w), float((y + fh / 2) / h),
                          float(fw / w), float(fh / h), 1.0))
    return [f for f in found if f[2] >= 0.02]


def sample(source, start, duration, fps=SAMPLE_FPS, detector=None, faces=None,
           keep_gray=40, size=None):
    """Detections for one clip: {"times", "faces", "objects", "cuts", "bars",
    "gray" (a few small grayscale frames for the median), "detector"}."""
    import cv2
    import framing
    face_kind, face_det = faces or face_detector()
    times, all_faces, objects, cuts, bars, gray = [], [], [], [], [], []
    previous = None
    for t, frame in read_frames(source, start, duration, fps, size=size):
        times.append(round(t, 3))
        all_faces.append(faces_in(face_kind, face_det, frame))
        objects.append(detector.detect(frame) if detector is not None else [])
        hist = cv2.calcHist([cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)], [0, 1], None,
                            [16, 8], [0, 180, 0, 256])
        hist = cv2.normalize(hist, hist).flatten()
        cuts.append(0.0 if previous is None else
                    float(cv2.compareHist(previous, hist, cv2.HISTCMP_BHATTACHARYYA)))
        previous = hist
        g = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        bars.append(framing.black_bars(g))
        gray.append(cv2.resize(g, (320, max(2, int(320 * g.shape[0] / g.shape[1])))))
    if keep_gray and len(gray) > keep_gray:
        step = len(gray) / float(keep_gray)
        gray = [gray[int(i * step)] for i in range(keep_gray)]
    return {"times": times, "faces": all_faces, "objects": objects, "cuts": cuts,
            "bars": bars, "gray": gray, "fps": fps,
            "detector": getattr(detector, "name", None) if detector else None,
            "face_detector": face_kind}


# --------------------------------------------------------------- facecam

def _median(values):
    values = sorted(values)
    if not values:
        return None
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2.0


def _inside(point, box, pad=0.0):
    x, y = point
    return box[0] - pad <= x <= box[2] + pad and box[1] - pad <= y <= box[3] + pad


def _intersection(a, b):
    return (max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
            * max(0.0, min(a[3], b[3]) - max(a[1], b[1])))


def _iou(a, b):
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def region_box(region):
    x, y, w, h = region
    return (x, y, x + w, y + h)


def clamp_region(region):
    x, y, w, h = (float(v) for v in region)
    x, y = min(max(x, 0.0), 0.98), min(max(y, 0.0), 0.98)
    w, h = min(max(w, 0.02), 1.0 - x), min(max(h, 0.02), 1.0 - y)
    return (round(x, 4), round(y, 4), round(w, 4), round(h, 4))


def _cluster_faces(times, faces):
    """Clusters of small faces at a fixed place: [(share, cx, cy, members)]."""
    clusters = []
    for i, found in enumerate(faces):
        for f in found:
            if f[2] > CAM_FACE_MAX_W:
                continue
            for c in clusters:
                if abs(f[0] - c["x"]) <= CAM_CLUSTER and abs(f[1] - c["y"]) <= CAM_CLUSTER:
                    if c["frames"] and c["frames"][-1] == i:
                        break
                    c["members"].append((i, f))
                    c["frames"].append(i)
                    n = len(c["members"])
                    c["x"] += (f[0] - c["x"]) / n
                    c["y"] += (f[1] - c["y"]) / n
                    break
            else:
                clusters.append({"x": f[0], "y": f[1], "members": [(i, f)], "frames": [i]})
    total = max(1, len(times))
    return sorted(((len(c["frames"]) / total, c["x"], c["y"], c["members"])
                   for c in clusters), key=lambda c: -c[0])


def snap_rectangle(gray_frames, region, search=0.06, strength=3.0, reach=0.15,
                   reach_in=None):
    """Snap region edges to a webcam border visible in the median frame.

    A bordered webcam keeps its frame while the gameplay around it changes,
    so in the median of many frames its edges are strong straight lines.
    Each edge is first searched within ``search`` of where it is; only when
    no border is found there, further out (up to ``reach``: growing the region
    never cuts the webcam) and, if ``reach_in`` is given (a region guessed from
    the face alone), further in. Returns (region, snapped_edges)."""
    if not gray_frames:
        return region, []
    import numpy as np
    import cv2
    stack = np.stack([g.astype(np.float32) for g in gray_frames if g.shape == gray_frames[0].shape])
    med = np.median(stack, axis=0)
    gx = np.abs(cv2.Sobel(med, cv2.CV_32F, 1, 0, ksize=3))
    gy = np.abs(cv2.Sobel(med, cv2.CV_32F, 0, 1, ksize=3))
    h, w = med.shape
    x1, y1, x2, y2 = region_box(region)
    rows = slice(int(y1 * h), max(int(y1 * h) + 1, int(y2 * h)))
    cols = slice(int(x1 * w), max(int(x1 * w) + 1, int(x2 * w)))
    col_profile = gx[rows, :].mean(axis=0)
    row_profile = gy[:, cols].mean(axis=1)
    snapped, edges = [x1, y1, x2, y2], []
    for k, (profile, value, size) in enumerate(((col_profile, x1, w), (row_profile, y1, h),
                                                (col_profile, x2, w), (row_profile, y2, h))):
        if value <= 0.005 or value >= 0.995:
            continue
        floor = strength * max(1e-6, float(np.median(profile)))
        outward = -1 if k < 2 else 1            # left/top grow down, right/bottom up
        for inner, outer in ((search, search), (reach_in or search, reach)):
            ends = (value - outward * inner, value + outward * outer)
            lo = int(max(0, min(ends) * size))
            hi = int(min(size - 1, max(ends) * size))
            if hi - lo < 3:
                continue
            window = profile[lo:hi + 1]
            peak = int(np.argmax(window))
            if window[peak] >= floor:
                snapped[k] = (lo + peak) / float(size)
                edges.append("left top right bottom".split()[k])
                break
    x1, y1, x2, y2 = snapped
    if x2 - x1 < 0.03 or y2 - y1 < 0.03:
        return region, []
    return (x1, y1, x2 - x1, y2 - y1), edges


def region_around_face(face, person_boxes=(), gray=()):
    """(region, method): the webcam around a webcam face (cx, cy, w, h) - the
    median person box when there is one, else a box grown from the face -
    anchored to near frame edges and snapped to a visible webcam border."""
    cx, cy, fw, fh = face
    face_box = (cx - fw / 2, cy - fh / 2, cx + fw / 2, cy + fh / 2)
    if person_boxes:
        x1 = _median([b[0] for b in person_boxes])
        y1 = _median([b[1] for b in person_boxes])
        x2 = _median([b[2] for b in person_boxes])
        y2 = _median([b[3] for b in person_boxes])
        method = "face + person box"
    else:
        x1, x2 = cx - 1.7 * fw, cx + 1.7 * fw
        y1, y2 = cy - 1.5 * fh, cy + 2.6 * fh
        method = "face"
    # Always keep the whole face with headroom.
    x1 = min(x1, face_box[0] - 0.5 * fw)
    x2 = max(x2, face_box[2] + 0.5 * fw)
    y1 = min(y1, face_box[1] - 0.6 * fh)
    y2 = max(y2, face_box[3] + 0.3 * fh)
    # A webcam near the frame edge is anchored to it.
    x1 = 0.0 if x1 < CAM_EDGE_SNAP else x1
    y1 = 0.0 if y1 < CAM_EDGE_SNAP else y1
    x2 = 1.0 if x2 > 1 - CAM_EDGE_SNAP else x2
    y2 = 1.0 if y2 > 1 - CAM_EDGE_SNAP else y2
    region = clamp_region((x1, y1, x2 - x1, y2 - y1))
    # A box grown from the face alone is a guess: its edges may also move in.
    region, edges = snap_rectangle(list(gray), region,
                                   reach_in=None if person_boxes else 0.15)
    if edges:
        method += " + border"
    return clamp_region(region), method


def find_facecam(samples, manual=None):
    """The webcam region for a clip (normalized x, y, w, h), or a "not found"
    result with the reason. Manual regions always win."""
    times = samples.get("times") or []
    if manual:
        region = clamp_region(manual)
        return {"found": True, "region": region, "method": "manual", "confidence": 1.0,
                "share": None, "face": None}
    clusters = _cluster_faces(times, samples.get("faces") or [])
    lo, hi = CAM_CENTER_BOX
    for share, cx, cy, members in clusters:
        if share < CAM_MIN_SHARE:
            break
        if lo < cx < hi and lo < cy < hi:
            continue                        # a face in the middle is a game character
        fw = _median([f[2] for _, f in members])
        fh = _median([f[3] for _, f in members])
        spread = max(_median([abs(f[0] - cx) for _, f in members]),
                     _median([abs(f[1] - cy) for _, f in members]))
        # The person box around the face (a cut-out webcam has no rectangle).
        boxes = []
        objects = samples.get("objects") or []
        for i, f in members:
            people = [o["box"] for o in (objects[i] if i < len(objects) else [])
                      if o["cls"] == "person" and _inside((f[0], f[1]), o["box"])
                      and o["box"][2] - o["box"][0] < 0.6]
            if people:
                boxes.append(max(people, key=lambda b: (b[2] - b[0]) * (b[3] - b[1])))
        region, method = region_around_face(
            (cx, cy, fw, fh), boxes if len(boxes) >= max(3, 0.3 * len(members)) else [],
            samples.get("gray") or [])
        confidence = round(min(1.0, share / 0.7) * max(0.0, 1.0 - spread / CAM_CLUSTER), 3)
        return {"found": True, "region": region, "method": method, "confidence": confidence,
                "share": round(share, 3), "face": tuple(round(v, 4) for v in (cx, cy, fw, fh)),
                "spread": round(spread, 4)}
    best = clusters[0][0] if clusters else 0.0
    return {"found": False, "region": None, "method": None, "confidence": 0.0,
            "share": round(best, 3),
            "reason": ("no face was detected in the sampled frames" if not clusters else
                       f"no face stays at one place outside the middle of the frame "
                       f"(best {best:.0%} of frames, needs {CAM_MIN_SHARE:.0%})")}


MIN_HIDDEN = 1.0           # seconds without the webcam before the top panel dims


def hidden_facecam(samples, facecam, shots=()):
    """[(start, end)] where the source shows no webcam at its place (editor
    transitions, full-screen gameplay): neither a face nor a detected person
    inside the region for at least MIN_HIDDEN seconds. Camera shots are not
    counted (they have their own treatment)."""
    if not facecam or not facecam.get("region"):
        return []
    times = samples.get("times") or []
    faces = samples.get("faces") or []
    objects = samples.get("objects") or []
    step = 1.0 / float(samples.get("fps") or SAMPLE_FPS)
    box = region_box(facecam["region"])
    seen = []
    for i, t in enumerate(times):
        face = any(_inside((f[0], f[1]), box) for f in (faces[i] if i < len(faces) else []))
        person = any(o["cls"] == "person" and _inside(((o["box"][0] + o["box"][2]) / 2,
                                                        (o["box"][1] + o["box"][3]) / 2), box)
                     for o in (objects[i] if i < len(objects) else []))
        in_shot = any(a <= t < b for a, b in shots)
        seen.append(face or person or in_shot)
    out, start = [], None
    for t, ok in zip(times + [None], seen + [True]):
        if not ok and start is None:
            start = t
        elif ok and start is not None:
            end = t if t is not None else times[-1] + step
            if end - start >= MIN_HIDDEN:
                out.append((round(start, 3), round(end, 3)))
            start = None
    return out


def camera_shots(samples, facecam):
    """[(start, end, (cx, cy, w, h))] where the video cut to a full-screen camera."""
    times = samples.get("times") or []
    faces = samples.get("faces") or []
    step = 1.0 / float(samples.get("fps") or SAMPLE_FPS)
    cam = region_box(facecam["region"]) if facecam and facecam.get("region") else None
    hits = []
    for t, found in zip(times, faces):
        big = [f for f in found if f[2] >= CAM_SHOT_FACE_W]
        small_at_cam = cam and any(_inside((f[0], f[1]), cam) and f[2] < CAM_SHOT_FACE_W
                                   for f in found)
        hits.append(max(big, key=lambda f: f[2]) if big and not small_at_cam else None)
    shots, run = [], []
    for t, hit in zip(times, hits):
        if hit:
            run.append((t, hit))
            continue
        if run and run[-1][0] - run[0][0] + step >= MIN_CAMSHOT:
            shots.append(run)
        run = []
    if run and run[-1][0] - run[0][0] + step >= MIN_CAMSHOT:
        shots.append(run)
    out = []
    for run in shots:
        face = tuple(_median([h[k] for _, h in run]) for k in range(4))
        out.append((round(run[0][0], 3), round(run[-1][0] + step, 3), face))
    return out


# --------------------------------------------------------------- tracking

def family(cls):
    return "person" if cls == "person" else "vehicle"


def subject_score(det):
    x1, y1, x2, y2 = det["box"]
    cx, cy, w, h = (x1 + x2) / 2, (y1 + y2) / 2, x2 - x1, y2 - y1
    central = math.exp(-((cx - 0.5) / 0.22) ** 2) * math.exp(-((cy - 0.6) / 0.3) ** 2)
    size = min(1.0, math.sqrt(max(0.0, w * h)) / 0.25)
    bonus = 1.2 if family(det["cls"]) == "vehicle" else 1.0
    return det["conf"] * (0.3 + 0.7 * central) * (0.4 + 0.6 * size) * bonus


def candidates_in(objects, cam_box):
    """Subject detections: big enough, not the webcam, not the whole frame."""
    out = []
    for o in objects or []:
        x1, y1, x2, y2 = o["box"]
        w = x2 - x1
        if w < MIN_BOX_W or w > MAX_BOX_W:
            continue
        if cam_box and (_inside(((x1 + x2) / 2, (y1 + y2) / 2), cam_box, 0.02)
                        or _iou(o["box"], cam_box) > 0.3):
            continue
        out.append(o)
    return out


def track_subject(samples, cam_region=None):
    """Per sampled frame: {"t", "box", "state", "track", "cls"}.

    state: "observed" (detected), "predicted" (briefly lost, extrapolated),
    "lost" (no reliable position) or "none" (no subject at all)."""
    times = samples.get("times") or []
    objects = samples.get("objects") or []
    cuts = samples.get("cuts") or [0.0] * len(times)
    cam_box = region_box(cam_region) if cam_region else None
    tracks, next_id = {}, 1
    primary, challenger, challenger_since = None, None, None
    out = []
    import framing
    for i, t in enumerate(times):
        if cuts[i] >= framing.CUT_THRESHOLD and i > 0:
            tracks, primary, challenger = {}, None, None       # new shot: start over
        dets = candidates_in(objects[i] if i < len(objects) else [], cam_box)
        # predict every live track to this time
        for tr in tracks.values():
            dt = t - tr["t"]
            vx, vy = tr["v"]
            b = tr["box"]
            tr["pred"] = (b[0] + vx * dt, b[1] + vy * dt, b[2] + vx * dt, b[3] + vy * dt)
        pairs = []
        for di, d in enumerate(dets):
            for tid, tr in tracks.items():
                if family(d["cls"]) != tr["family"]:
                    continue
                iou = _iou(d["box"], tr["pred"])
                dc = math.hypot((d["box"][0] + d["box"][2] - tr["pred"][0] - tr["pred"][2]) / 2,
                                (d["box"][1] + d["box"][3] - tr["pred"][1] - tr["pred"][3]) / 2)
                if iou >= MATCH_IOU or dc <= MATCH_DIST:
                    pairs.append((iou - dc, di, tid))
        used_d, used_t = set(), set()
        for _, di, tid in sorted(pairs, reverse=True):
            if di in used_d or tid in used_t:
                continue
            used_d.add(di)
            used_t.add(tid)
            tr, d = tracks[tid], dets[di]
            dt = max(1e-3, t - tr["t"])
            new_v = ((d["box"][0] + d["box"][2] - tr["box"][0] - tr["box"][2]) / 2 / dt,
                     (d["box"][1] + d["box"][3] - tr["box"][1] - tr["box"][3]) / 2 / dt)
            tr["v"] = tuple(0.6 * a + 0.4 * b for a, b in zip(tr["v"], new_v))
            tr.update(box=d["box"], t=t, seen=t, cls=d["cls"], conf=d["conf"],
                      hits=tr["hits"] + 1, score=subject_score(d))
        for di, d in enumerate(dets):
            if di not in used_d:
                tracks[next_id] = {"id": next_id, "box": d["box"], "t": t, "seen": t,
                                   "v": (0.0, 0.0), "cls": d["cls"], "family": family(d["cls"]),
                                   "conf": d["conf"], "hits": 1, "score": subject_score(d),
                                   "pred": d["box"]}
                next_id += 1
        for tid in [k for k, tr in tracks.items() if t - tr["seen"] > REACQUIRE_MAX]:
            del tracks[tid]
            if tid == primary:
                primary = None
        visible = {k: tr for k, tr in tracks.items() if tr["seen"] == t}
        # entering / leaving a vehicle hands the subject over
        if primary in tracks and primary in visible and tracks[primary]["family"] == "person":
            p = tracks[primary]["box"]
            pc = ((p[0] + p[2]) / 2, (p[1] + p[3]) / 2)
            p_area = (p[2] - p[0]) * (p[3] - p[1])
            for k, tr in visible.items():
                b = tr["box"]
                # a real vehicle: seen for a few frames, not a frame-filling
                # false hit, and clearly bigger than the person getting in
                if tr["family"] == "vehicle" and tr["hits"] >= 3 and _inside(pc, b) and \
                        b[2] - b[0] <= 0.6 and p_area < 0.5 * (b[2] - b[0]) * (b[3] - b[1]):
                    primary, challenger = k, None
                    break
        # the followed person vanished where a vehicle is: they got in
        if primary in tracks and primary not in visible and \
                tracks[primary]["family"] == "person":
            p = tracks[primary]["box"]
            p_area = max(1e-9, (p[2] - p[0]) * (p[3] - p[1]))
            inside = [k for k, tr in visible.items() if tr["family"] == "vehicle" and
                      _intersection(p, tr["box"]) / p_area >= 0.3]
            if inside:
                primary, challenger = max(inside, key=lambda k: visible[k]["score"]), None
        if primary not in tracks or (primary not in visible
                                     and t - tracks[primary]["seen"] > PREDICT_MAX):
            if visible:
                if primary in tracks and tracks[primary]["family"] == "vehicle":
                    last = tracks[primary]["box"]
                    lc = ((last[0] + last[2]) / 2, (last[1] + last[3]) / 2)
                    near = [k for k, tr in visible.items() if tr["family"] == "person"
                            and math.hypot((tr["box"][0] + tr["box"][2]) / 2 - lc[0],
                                           (tr["box"][1] + tr["box"][3]) / 2 - lc[1]) < 0.15]
                    if near:                # got out of the vehicle
                        primary, challenger = near[0], None
                if primary not in visible:
                    primary = max(visible, key=lambda k: visible[k]["score"])
                    challenger = None
            elif primary not in tracks:
                primary = None
        elif visible and primary in visible:
            best = max(visible, key=lambda k: visible[k]["score"])
            if best != primary and visible[best]["score"] >= \
                    SWITCH_RATIO * visible[primary]["score"]:
                if challenger != best:
                    challenger, challenger_since = best, t
                elif t - challenger_since >= SWITCH_HOLD:
                    primary, challenger = best, None
            else:
                challenger = None
        if primary is None:
            out.append({"t": t, "box": None, "state": "none", "track": None, "cls": None})
            continue
        tr = tracks[primary]
        if primary in visible:
            out.append({"t": t, "box": tr["box"], "state": "observed", "track": primary,
                        "cls": tr["cls"], "v": tr["v"]})
        elif t - tr["seen"] <= PREDICT_MAX:
            decay = max(0.0, 1.0 - (t - tr["seen"]) / PREDICT_MAX)
            b = tr["box"]
            dt = t - tr["seen"]
            vx, vy = tr["v"][0] * decay, tr["v"][1] * decay
            box = (b[0] + vx * dt, b[1] + vy * dt, b[2] + vx * dt, b[3] + vy * dt)
            out.append({"t": t, "box": box, "state": "predicted", "track": primary,
                        "cls": tr["cls"], "v": (vx, vy)})
        else:
            out.append({"t": t, "box": None, "state": "lost", "track": primary,
                        "cls": tr["cls"]})
    return out


# --------------------------------------------------------------- panel geometry

def _floor_even(v):
    v = int(math.floor(v + 1e-9))
    return max(0, v - v % 2)


CAM_PAD = 0.01              # of the frame, added around the webcam region


def facecam_box(region, W, H, pad=CAM_PAD):
    """The webcam region in source pixels (x, y, w, h): even-aligned, inside
    the frame, grown outwards (never shrunk) by ``pad`` so no webcam pixel is
    left out (a detected border is only accurate to a few pixels); an edge
    within 2 % of the frame border reaches it."""
    x, y, w, h = region
    x1, y1 = math.floor((x - pad) * W + 1e-9), math.floor((y - pad) * H + 1e-9)
    x2 = math.ceil((x + w + pad) * W - 1e-9)
    y2 = math.ceil((y + h + pad) * H - 1e-9)
    x1 = 0 if x1 <= 0.02 * W else x1 - x1 % 2
    y1 = 0 if y1 <= 0.02 * H else y1 - y1 % 2
    x2 = W if x2 >= 0.98 * W else min(W, x2 + x2 % 2)
    y2 = H if y2 >= 0.98 * H else min(H, y2 + y2 % 2)
    return int(x1), int(y1), int(max(2, x2 - x1)), int(max(2, y2 - y1))


CAM_INSET = 0.01            # of the frame, taken off each side for the top panel
CAM_INSET_REL = 0.04        # plus this share of the webcam's own width / height
                            # (as CAM_PAD: a detected border is only accurate to a
                            # few pixels, so the webcam frame and gameplay stay out)
FACE_LINE = 0.45            # the face's height in the top panel when it is cut


EDGE_SAFETY = 3             # px kept inside a measured webcam edge
EDGE_FRAMES = 5             # frames of the clip the edges are measured on
EDGE_MIN_STEP = 12          # luma step that counts as the webcam's edge
HEAD_ABOVE = 1.0            # face heights above the face centre: top of the head
SHOULDERS_WIDE = 1.6        # face widths either side of the face centre
SHOULDERS_BELOW = 2.5       # face heights below the face centre


def person_box(face, W, H):
    """(x1, y1, x2, y2) in pixels the streamer's head and shoulders roughly
    take, from the face (centre x, centre y, w, h, normalized)."""
    fx, fy, fw, fh = face[0] * W, face[1] * H, face[2] * W, face[3] * H
    return (fx - SHOULDERS_WIDE * fw, fy - HEAD_ABOVE * fh,
            fx + SHOULDERS_WIDE * fw, fy + SHOULDERS_BELOW * fh)


def _insets(region, W, H, inset=CAM_INSET):
    x, y, w, h = region
    return (inset + CAM_INSET_REL * w) * W, (inset + CAM_INSET_REL * h) * H


def _edge_in(profiles, lo, hi, inner):
    """Position of the webcam edge in 1-D luma ``profiles`` (one per frame)
    between index lo and hi: the step between i and i+1. In each frame the
    most inward clear step counts (a border has a step on both sides: its
    inner one is the picture's edge), then the most inward over the frames
    (``inner`` "max" or "min"), so an error only moves the crop inwards.
    None when not every frame shows a clear step there."""
    import numpy as np
    found = []
    for prof in profiles:
        seg = prof[lo:hi + 1]
        if len(seg) < 3:
            return None
        steps = np.abs(np.diff(seg))
        peak = float(steps.max())
        if peak < max(EDGE_MIN_STEP, 4 * float(np.median(steps))):
            return None
        clear = np.nonzero(steps >= max(EDGE_MIN_STEP, 0.5 * peak))[0]
        found.append(lo + int(clear.max() if inner == "max" else clear.min()))
    return max(found) if inner == "max" else min(found)


def webcam_edges(source, start, duration, region, W, H, face, count=EDGE_FRAMES):
    """Measured webcam edges (pixels) on the sides where the safety inset
    would cut into the streamer's head or shoulders: {"top": first row,
    "bottom": row after the last, "left": first column, "right": column
    after the last} of the webcam picture, EDGE_SAFETY inside its edge. A
    side is only measured inside the detected region plus the inset band
    (never further out), and only kept when every sampled frame shows the
    edge; otherwise the inset applies there. {} when nothing is cut.
    Without a face (a region marked by hand) every side is measured."""
    import numpy as np
    x, y, w, h = region
    rx1, ry1 = int(math.floor(x * W)), int(math.floor(y * H))
    rx2, ry2 = int(math.ceil((x + w) * W)), int(math.ceil((y + h) * H))
    ix, iy = _insets(region, W, H)
    if face:
        px1, py1, px2, py2 = person_box(face, W, H)
        need = {"top": ry1 + iy > py1, "bottom": ry2 - iy < py2,
                "left": rx1 + ix > px1, "right": rx2 - ix < px2}
    else:
        need = dict.fromkeys(("top", "bottom", "left", "right"), True)
    if not any(need.values()):
        return {}
    m = 4                                     # look a little outside too
    cx1, cy1 = max(0, rx1 - m), max(0, ry1 - m)
    cx1, cy1 = cx1 - cx1 % 2, cy1 - cy1 % 2   # 4:2:0 video crops on even pixels
    cx2, cy2 = min(W, rx2 + m), min(H, ry2 + m)
    cw, ch = _floor_even(cx2 - cx1), _floor_even(cy2 - cy1)
    frames = []
    for k in range(count):
        t = start + duration * (k + 0.5) / count
        raw = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{t:.3f}", "-i",
                              str(source), "-frames:v", "1", "-vf",
                              f"crop={cw}:{ch}:{cx1}:{cy1}", "-f", "rawvideo", "-pix_fmt",
                              "gray", "-"], capture_output=True, check=True,
                             timeout=60).stdout
        if len(raw) >= cw * ch:
            frames.append(np.frombuffer(raw[:cw * ch], np.uint8).reshape(ch, cw)
                          .astype(float))
    if len(frames) < 2:
        return {}
    # profiles across the middle 70 % of the other axis (away from corners)
    mx1, mx2 = int(0.15 * cw), max(int(0.15 * cw) + 1, int(0.85 * cw))
    my1, my2 = int(0.15 * ch), max(int(0.15 * ch) + 1, int(0.85 * ch))
    rows = [f[:, mx1:mx2].mean(axis=1) for f in frames]
    cols = [f[my1:my2, :].mean(axis=0) for f in frames]
    edges = {}
    band_y, band_x = int(math.ceil(iy)), int(math.ceil(ix))
    if need["top"]:
        lo = max(0, ry1 - cy1 - 3)
        e = _edge_in(rows, lo, ry1 - cy1 + band_y, "max")
        if e is not None:
            edges["top"] = max(ry1, cy1 + e + 1 + EDGE_SAFETY)
    if need["bottom"]:
        hi = min(ch - 1, ry2 - cy1 + 2)
        e = _edge_in(rows, max(0, ry2 - cy1 - band_y), hi, "min")
        if e is not None:
            edges["bottom"] = min(ry2, cy1 + e + 1 - EDGE_SAFETY)
    if need["left"]:
        e = _edge_in(cols, max(0, rx1 - cx1 - 3), rx1 - cx1 + band_x, "max")
        if e is not None:
            edges["left"] = max(rx1, cx1 + e + 1 + EDGE_SAFETY)
    if need["right"]:
        hi = min(cw - 1, rx2 - cx1 + 2)
        e = _edge_in(cols, max(0, rx2 - cx1 - band_x), hi, "min")
        if e is not None:
            edges["right"] = min(rx2, cx1 + e + 1 - EDGE_SAFETY)
    # only where it gives the person more room than the inset
    keep = {"top": lambda v: v < ry1 + iy, "bottom": lambda v: v > ry2 - iy,
            "left": lambda v: v < rx1 + ix, "right": lambda v: v > rx2 - ix}
    return {k: int(v) for k, v in edges.items() if keep[k](v)}


def streamer_crop(region, W, H, panel_w, panel_h, face=None, inset=CAM_INSET, edges=None):
    """The top panel's picture in source pixels (x, y, w, h): the largest crop
    with the panel's aspect inside the webcam region, so the streamer fills
    the whole panel without being stretched.

    The region is first shrunk on each side by ``inset`` of the frame plus
    CAM_INSET_REL of the region (never grown): a detected edge can be off by
    about 1 % of the frame, so the webcam's border and the gameplay just
    outside it cannot reach the top panel. ``edges`` (webcam_edges) replace
    the inset on sides where it would cut into the person. The
    cut side is placed on the face (``face`` = centre x, centre y, w, h,
    normalized): centred across, and the face at FACE_LINE of the height, so
    head and shoulders stay in; without a face, the middle."""
    x, y, w, h = region
    ix, iy = inset + CAM_INSET_REL * w, inset + CAM_INSET_REL * h
    edges = edges or {}
    x1 = math.ceil((x + ix) * W - 1e-9) if edges.get("left") is None else edges["left"]
    y1 = math.ceil((y + iy) * H - 1e-9) if edges.get("top") is None else edges["top"]
    x1 = min(W - 4, max(0, int(x1), math.floor(x * W)))
    y1 = min(H - 4, max(0, int(y1), math.floor(y * H)))
    x1, y1 = x1 + x1 % 2, y1 + y1 % 2
    x2 = math.floor((x + w - ix) * W + 1e-9) if edges.get("right") is None else edges["right"]
    y2 = math.floor((y + h - iy) * H + 1e-9) if edges.get("bottom") is None else edges["bottom"]
    x2 = max(x1 + 4, min(W, int(x2), math.ceil((x + w) * W)))
    y2 = max(y1 + 4, min(H, int(y2), math.ceil((y + h) * H)))
    bw, bh = x2 - x1, y2 - y1
    aspect = panel_w / float(panel_h)
    if bw / float(bh) > aspect:          # wider than the panel: cut the sides
        ch = _floor_even(bh)
        cw = _floor_even(ch * aspect)
    else:                                # taller: cut top and bottom
        cw = _floor_even(bw)
        ch = _floor_even(cw / aspect)
    cw, ch = max(2, min(cw, _floor_even(bw))), max(2, min(ch, _floor_even(bh)))
    if face:
        fx, fy = face[0] * W, face[1] * H
    else:
        fx, fy = x1 + bw / 2.0, y1 + bh / 2.0 + (FACE_LINE - 0.5) * ch
    cx = int(round(min(max(fx - cw / 2.0, x1), x2 - cw)))
    cy = int(round(min(max(fy - FACE_LINE * ch, y1), y2 - ch)))
    cx, cy = cx - cx % 2, cy - cy % 2    # even for 4:2:0 video, still inside
    cx, cy = max(cx, x1), max(cy, y1)
    return int(cx), int(cy), int(cw), int(ch)


def cover_crop(box, panel_w, panel_h):
    """The largest centred crop with the panel's aspect inside ``box``
    (x, y, w, h in pixels): fills the panel, nothing stretched."""
    x, y, w, h = box
    aspect = panel_w / float(panel_h)
    ch = _floor_even(min(h, w / aspect))
    cw = _floor_even(min(w, ch * aspect))
    cx = x + (w - cw) // 4 * 2
    cy = y + (h - ch) // 4 * 2
    return int(cx), int(cy), max(2, cw), max(2, ch)


def active_rows(H, bars=(0.0, 0.0)):
    """(first row, height) of the picture between letterbox bars."""
    top, bottom = bars or (0.0, 0.0)
    if not top and not bottom:
        return 0, H
    top_px = _even(top * H) if top else 0
    return top_px, _even(H - top_px - bottom * H)


def gameplay_area(region, W, H, panel_w, panel_h, bars=(0.0, 0.0)):
    """Where the gameplay panel may take its picture from.

    {"box": (x, y, w, h)} is the largest strip of the picture beside, above or
    below the webcam (no webcam pixel, no letterbox bar), and {"crop": (w, h)}
    the largest crop with the panel's aspect that fits in it - all in source
    pixels. The strip that allows the biggest crop wins (the least zoom); a
    side strip keeps the full picture height. Without a webcam it is the
    whole picture."""
    y0, ah = active_rows(H, bars)
    y1 = y0 + ah
    if region:
        cx, cy, cw, ch = facecam_box(region, W, H)
        top_end, bottom_start = min(max(cy, y0), y1), min(max(cy + ch, y0), y1)
        candidates = [(0, y0, cx, ah),                                   # left of it
                      (cx + cw, y0, W - cx - cw, ah),                    # right of it
                      (0, y0, W, top_end - y0),                          # above it
                      (0, bottom_start, W, y1 - bottom_start)]           # below it
    else:
        candidates = [(0, y0, W, ah)]
    aspect = panel_w / float(panel_h)
    best = None
    for x, y, w, h in candidates:
        if w < 16 or h < 16:
            continue
        gh = _floor_even(min(h, w / aspect))
        gw = _floor_even(gh * aspect)
        if gw > w:
            gw = _floor_even(w)
            gh = _floor_even(gw / aspect)
        if gw < 2 or gh < 2:
            continue
        if best is None or gw * gh > best["crop"][0] * best["crop"][1]:
            best = {"box": (int(x), int(y), int(w), int(h)), "crop": (gw, gh)}
    if best is None:            # a webcam covering everything: use the picture
        gh = _floor_even(min(ah, W / aspect))
        best = {"box": (0, y0, W, ah), "crop": (_floor_even(gh * aspect), gh)}
    return best


def area_bounds(area, W):
    """Normalized (lowest, highest) crop centre inside the gameplay area."""
    x, _, w, _ = area["box"]
    gw = area["crop"][0]
    return (x + gw / 2.0) / W, (x + w - gw / 2.0) / W


# --------------------------------------------------------------- crop path

def crop_width(W, H, panel_w, panel_h, bars=(0.0, 0.0)):
    """Normalized width of the full-height crop with the panel's aspect."""
    usable = H * (1.0 - sum(bars))
    return min(1.0, usable * panel_w / float(panel_h) / float(W))


def plan_path(frames, crop_w, cuts=None, bounds=None):
    """(path [(t, centre)], kinds ["track"|"wide"] per frame). ``bounds``
    limits the crop centre (normalized; default: the whole frame)."""
    half = crop_w / 2.0
    margin = SAFE_MARGIN * crop_w
    lo_c, hi_c = bounds or (half, 1.0 - half)
    home = (lo_c + hi_c) / 2.0
    path, kinds = [], []
    camera = None
    moving = False
    step = (frames[1]["t"] - frames[0]["t"]) if len(frames) > 1 else 1.0 / SAMPLE_FPS
    max_step = MAX_SPEED * crop_w * step
    import framing
    cuts = cuts or [0.0] * len(frames)
    for i, f in enumerate(frames):
        box = f.get("box")
        if cuts[i] >= framing.CUT_THRESHOLD:
            camera = None
        if box is None or f["state"] not in ("observed", "predicted"):
            kinds.append("unknown")
            path.append((f["t"], camera if camera is not None else home))
            continue
        x1, x2 = box[0], box[2]
        if x2 - x1 > crop_w * 0.98:
            kinds.append("big")             # bigger than the crop: show everything
            path.append((f["t"], camera if camera is not None else
                         min(max((x1 + x2) / 2, lo_c), hi_c)))
            continue
        # The margin is soft: a subject almost as wide as the crop still fits.
        margin = min(SAFE_MARGIN * crop_w, max(0.0, (crop_w - (x2 - x1)) / 2))
        vx = (f.get("v") or (0.0, 0.0))[0]
        lead = max(-LEAD_MAX * crop_w, min(LEAD_MAX * crop_w, vx * LEAD_SECONDS))
        target = (x1 + x2) / 2 + lead
        low, high = x2 - half + margin, x1 + half - margin    # subject stays inside
        if camera is None:
            camera, moving = target, False
        else:
            offset = target - camera
            if moving or abs(offset) > DEADZONE * crop_w:
                move = max(-max_step, min(max_step, EASE * offset))
                camera += move
                moving = abs(target - camera) > 0.03 * crop_w
        camera = min(max(camera, low), high)               # safety beats smoothness
        camera = min(max(camera, lo_c), hi_c)
        fits = camera - half <= x1 + 1e-6 and camera + half >= x2 - 1e-6
        kinds.append("track" if fits else "big")
        path.append((f["t"], camera))
    return path, kinds


def _runs(kinds):
    i = 0
    while i < len(kinds):
        j = i
        while j < len(kinds) and kinds[j] == kinds[i]:
            j += 1
        yield i, j, kinds[i]
        i = j


def segments_from(times, kinds, duration, step):
    """Merge per-frame kinds ("track", "unknown" = subject position unsure,
    "big" = subject wider than the crop) into [(start, end, "track"|"wide")].

    Hysteresis so the view never flickers: a short unsure gap between tracked
    stretches holds the tracked view (the position is predicted), a very
    short "too big" blip is detection jitter, and a tracked stretch shorter
    than MIN_TRACK_RUN is not worth a switch - it stays wide."""
    if not times:
        return [(0.0, float(duration), "wide")]
    kinds = list(kinds)
    for i, j, kind in list(_runs(kinds)):
        between = 0 < i and j < len(kinds) and kinds[i - 1] == "track" == kinds[j]
        hold = MAX_GAP_HOLD if kind == "unknown" else MAX_BIG_HOLD
        if kind != "track" and between and (j - i) * step <= hold:
            kinds[i:j] = ["track"] * (j - i)
    for i, j, kind in list(_runs(kinds)):
        if kind == "track" and (j - i) * step < MIN_TRACK_RUN:
            kinds[i:j] = ["wide"] * (j - i)
    kinds = ["track" if k == "track" else "wide" for k in kinds]
    out = []
    for i, j, kind in _runs(kinds):
        out.append((times[i], times[j] if j < len(times) else float(duration), kind))
    out[0] = (0.0, out[0][1], out[0][2])
    out[-1] = (out[-1][0], float(duration), out[-1][2])
    return [(round(a, 3), round(b, 3), k) for a, b, k in out]


def smooth_centres(path, kinds, frames, crop_w, window=5, bounds=None):
    """Moving average inside tracked runs, re-clamped to the safety bounds."""
    half, margin = crop_w / 2.0, SAFE_MARGIN * crop_w
    lo_c, hi_c = bounds or (half, 1.0 - half)
    out = list(path)
    for i, (t, c) in enumerate(path):
        if kinds[i] != "track":
            continue
        values = [path[j][1] for j in range(max(0, i - window // 2),
                                            min(len(path), i + window // 2 + 1))
                  if kinds[j] == "track"]
        c = sum(values) / len(values)
        box = frames[i].get("box")
        if box:
            soft = min(margin, max(0.0, (crop_w - (box[2] - box[0])) / 2))
            c = min(max(c, box[2] - half + soft), box[0] + half - soft)
        out[i] = (t, min(max(c, lo_c), hi_c))
    return out


def plan(samples, duration, W, H, panel_w, panel_h, framing="track", facecam=None,
         manual_x=None):
    """The complete layout plan for one clip (see the module docstring)."""
    import framing as framing_mod
    times = samples.get("times") or []
    step = 1.0 / float(samples.get("fps") or SAMPLE_FPS)
    cam = facecam if facecam is not None else find_facecam(samples)
    shots = camera_shots(samples, cam) if cam.get("found") else []
    bars = framing_mod.letterbox(samples.get("bars") or [], None,
                                 framing_mod.LETTERBOX_CROP_SHARE) \
        if samples.get("bars") else (0.0, 0.0)
    area = gameplay_area(cam.get("region") if cam.get("found") else None,
                         W, H, panel_w, panel_h, bars)
    crop_w = area["crop"][0] / float(W)
    bounds = area_bounds(area, W)
    result = {"version": VERSION, "layout": "stream", "facecam": cam,
              "gameplay_area": area,
              "camera_shots": [(a, b) for a, b, _ in shots],
              "facecam_hidden": (hidden_facecam(samples, cam, [(a, b) for a, b, _ in shots])
                                 if cam.get("found") and cam.get("method") != "manual"
                                 and samples.get("detector") else []),
              "camera_shot_face": shots[0][2] if shots else None,
              "framing": framing, "crop_w": round(crop_w, 4), "bars": bars,
              "path": [], "segments": [], "subject": None, "status": {}}
    result["status"]["facecam"] = (cam["method"] == "manual" and "manual") or \
        ("detected" if cam.get("found") else "not_found")
    if framing == "wide" or not times:
        result["segments"] = [(0.0, float(duration), "wide")]
        result["status"]["tracking"] = "wide (chosen)" if framing == "wide" else "no frames"
        return result
    if framing == "manual":
        x = sum(bounds) / 2.0 if manual_x is None else float(manual_x)
        x = min(max(x, bounds[0]), bounds[1])
        result["path"] = [(0.0, x)]
        result["segments"] = [(0.0, float(duration), "track")]
        result["status"]["tracking"] = "manual position"
        return result
    if not samples.get("detector"):
        result["segments"] = [(0.0, float(duration), "wide")]
        result["status"]["tracking"] = "off: no object detector available"
        return result
    frames = track_subject(samples, cam.get("region") if cam.get("found") else None)
    path, kinds = plan_path(frames, crop_w, samples.get("cuts"), bounds)
    path = smooth_centres(path, kinds, frames, crop_w, bounds=bounds)
    segments = segments_from(times, kinds, duration, step)
    tracked = [(a, b) for a, b, k in segments if k == "track"]
    if tracked:
        # hold the last tracked position through wide stretches (no jumps)
        result["path"] = path
    result["segments"] = segments
    states = [f["state"] for f in frames]
    n = max(1, len(states))
    classes = {}
    for f in frames:
        if f["state"] == "observed":
            classes[f["cls"]] = classes.get(f["cls"], 0) + 1
    tracked_time = sum(b - a for a, b in tracked)
    result["subject"] = {
        "observed": round(states.count("observed") / n, 3),
        "predicted": round(states.count("predicted") / n, 3),
        "lost": round((states.count("lost") + states.count("none")) / n, 3),
        "classes": {k: round(v / n, 3) for k, v in sorted(classes.items(),
                                                          key=lambda kv: -kv[1])},
        "tracks_used": len({f["track"] for f in frames if f["track"]}),
        "tracked_share": round(tracked_time / max(1e-6, float(duration)), 3),
        "label": "tracked subject (detector classes, not identified as the player)"}
    share = result["subject"]["tracked_share"]
    result["status"]["tracking"] = ("tracked" if share >= 0.7 else
                                    "partly tracked, wide view elsewhere" if share > 0 else
                                    "wide view: no reliable subject")
    return result


def analyze_clip(source, start, duration, framing="track", facecam_manual=None,
                 manual_x=None, panel=(1080, 1190), project_facecam=None, size=None,
                 fallback_face=None):
    """Sample a clip and plan its layout. Never raises for missing models:
    the plan says what was (not) available. ``fallback_face`` (cx, cy, w, h)
    is a webcam face found elsewhere (framing.py) used when no webcam is
    found here."""
    import vision
    W, H = size or probe_size(source)
    detector = vision.load_detector() if framing == "track" else None
    samples = sample(source, start, duration, detector=detector, size=(W, H))
    cam = find_facecam(samples, facecam_manual)
    if not cam.get("found") and project_facecam and project_facecam.get("found"):
        cam = {**project_facecam, "method": project_facecam.get("method", "") +
               " (from the whole video)"}
    elif (cam.get("found") and not facecam_manual and project_facecam
          and project_facecam.get("found") and cam.get("face")
          and _inside(cam["face"][:2], region_box(project_facecam["region"]))):
        # The same webcam: its outline found over the whole video (many frames
        # spread over it) is steadier than one clip's few seconds, where a
        # person box can stretch it. The clip's face still places the crop.
        cam = {**project_facecam, "face": cam["face"],
               "method": project_facecam.get("method", "") + " (whole video; clip agrees)"}
    if not cam.get("found") and fallback_face:
        region, method = region_around_face(tuple(fallback_face)[:4], (),
                                            samples.get("gray") or [])
        cam = {"found": True, "region": region, "method": method + " (framing facecam)",
               "confidence": None, "share": None, "face": tuple(fallback_face)[:4]}
    result = plan(samples, duration, W, H, panel[0], panel[1], framing, cam, manual_x)
    result["samples"] = len(samples["times"])
    result["detector"] = samples.get("detector")
    result["face_detector"] = samples.get("face_detector")
    return result


def cached_facecam(cache_dir):
    """The whole-video facecam saved by project_facecam (by this VERSION), or
    None: for renders from downloaded sections, where the full video that
    was checked is not at hand."""
    import json
    try:
        data = json.loads((Path(cache_dir) / "facecam.json").read_text(encoding="utf-8"))
        identity = data.get("identity") or []
        if len(identity) > 3 and identity[3] == VERSION:
            return data.get("facecam")
    except (OSError, ValueError, AttributeError):
        pass
    return None


def project_facecam(source, duration, cache_dir, count=48, size=None):
    """Facecam for the whole video from frames spread over it (cached)."""
    import json
    import vision
    cache = Path(cache_dir) / "facecam.json"
    try:
        stat = os.stat(source)
        identity = [str(source), stat.st_size, int(stat.st_mtime), VERSION, count]
    except OSError:
        identity = None
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        if identity and data.get("identity") == identity:
            return data["facecam"]
    except (OSError, ValueError, KeyError):
        pass
    import cv2
    detector = vision.load_detector()
    kind, faces = face_detector()
    W, H = size or probe_size(source)
    w, h = _even(DET_W), _even(DET_W * H / float(W))
    samples = {"times": [], "faces": [], "objects": [], "gray": [], "fps": 1.0}
    for k in range(count):
        t = duration * (k + 0.5) / count
        try:
            raw = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{t:.2f}",
                                  "-i", str(source), "-frames:v", "1", "-vf",
                                  f"scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "bgr24",
                                  "-"], capture_output=True, check=True, timeout=60).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        if len(raw) < w * h * 3:
            continue
        import numpy as np
        frame = np.frombuffer(raw[:w * h * 3], np.uint8).reshape(h, w, 3)
        samples["times"].append(round(t, 2))
        samples["faces"].append(faces_in(kind, faces, frame))
        samples["objects"].append(detector.detect(frame) if detector else [])
        g = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        samples["gray"].append(cv2.resize(g, (320, max(2, int(320 * h / w)))))
    cam = find_facecam(samples)
    cam["sampled_frames"] = len(samples["times"])
    if identity:
        try:
            cache.write_text(json.dumps({"identity": identity, "facecam": cam}),
                             encoding="utf-8")
        except OSError:
            pass
    return cam
