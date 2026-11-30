"""Visual verification of shortlisted story clips (local, CPU only).

The story judge reads the transcript; it cannot know whether the video shows
what the streamer talks about. For every selected story this samples one
frame per second over the whole clip and runs the local detectors (YuNet
faces, NanoDet objects - see vision.py), then compares what the transcript
describes with what the frames show:

    vehicle words (car, drive, chase, steal...)  -> car / truck / bus / motorcycle
    aircraft words (plane, airport, flying...)    -> airplane
    boat words                                    -> boat
    bike words                                    -> motorcycle / bicycle
    people / fight words                          -> person
    helicopter words                              -> UNVERIFIABLE (no such class)

Detections inside the streamer's facecam are ignored (the streamer is a
"person" too), and frames that are a full-screen camera shot or black are not
counted as gameplay.

Result per clip (``candidate["visual"]``): status "verified" (everything the
transcript describes that the detector knows was seen), "partly", "not_seen"
(it describes e.g. a car chase and no vehicle was detected in any sampled
gameplay frame), "unverifiable" (nothing checkable described, or only
helicopters) or "unavailable" (no model / no video). Evidence stays separated
in ``candidate["evidence"]``: transcript, audio, visual - and the list of
claims that remain unverified. A "not_seen" story is moved from the selection
to the review list with the reason; nothing else changes a score. The game is
not real footage: the detector misses objects, so "not_seen" means "not
confirmed", never "proven absent".
"""
import json
import os
import re
from pathlib import Path

VERSION = 1
SAMPLE_FPS = 1.0
MAX_FRAMES = 150
SEEN_SHARE = 0.08          # an object class counts as shown in >= this share ...
SEEN_MIN = 3               # ... and at least this many gameplay frames
CACHE = "visual_cache.json"

EXPECT = [
    ("vehicle", re.compile(r"\b(cars?|driv\w*|drove|truck|chase|chasing|crash\w*|rac(e|ing)|"
                           r"whip|lambo\w*|ride|road|highway|stole the|steal\w*( a| the| this)? "
                           r"(car|ride|whip|truck))\b", re.I),
     ("car", "truck", "bus", "motorcycle")),
    ("airplane", re.compile(r"\b(plane|airplane|jet|airport|pilot|flying|fly|landing)\b", re.I),
     ("airplane",)),
    ("boat", re.compile(r"\b(boat|jet ?ski|yacht|ship)\b", re.I), ("boat",)),
    ("bike", re.compile(r"\b(bike|motorcycle|motorbike|dirt ?bike|bicycle)\b", re.I),
     ("motorcycle", "bicycle")),
    ("people", re.compile(r"\b(fight\w*|punch\w*|shoot\w*|shot|gun|rob\w*|attack\w*|cops?|"
                          r"police|guy|dude|lady|man|woman|someone|people)\b", re.I),
     ("person",)),
    ("helicopter", re.compile(r"\b(helicopter|heli|chopper)\b", re.I), None),
]


def expectations(text):
    """[(label, classes or None)] described by the story text."""
    return [(label, classes) for label, pattern, classes in EXPECT if pattern.search(text or "")]


def summarize(frames, cam_box, expected):
    """Pure decision from per-frame detections (testable without video).

    frames: [{"faces": [...], "objects": [...], "dark": bool}]"""
    import gamelayout
    gameplay = []
    camera = 0
    for f in frames:
        big = any(face[2] >= gamelayout.CAM_SHOT_FACE_W for face in f.get("faces") or [])
        if f.get("dark"):
            continue
        if big:
            camera += 1
            continue
        gameplay.append(f)
    counts = {}
    for f in gameplay:
        seen = {o["cls"] for o in gamelayout.candidates_in(f.get("objects"), cam_box)}
        for cls in seen:
            counts[cls] = counts.get(cls, 0) + 1
    n = len(gameplay)
    checks, unverified = [], []
    for label, classes in expected:
        if classes is None:
            checks.append({"claim": label, "status": "unverifiable",
                           "why": "the local detector has no helicopter class"})
            unverified.append(label)
            continue
        hits = max((counts.get(c, 0) for c in classes), default=0)
        share = hits / n if n else 0.0
        ok = n > 0 and hits >= SEEN_MIN and share >= SEEN_SHARE
        checks.append({"claim": label, "classes": list(classes), "frames": hits,
                       "share": round(share, 3), "status": "seen" if ok else "not_seen"})
        if not ok:
            unverified.append(label)
    checkable = [c for c in checks if c["status"] != "unverifiable"]
    if not frames:
        status = "unavailable"
    elif not checkable:
        status = "unverifiable"
    elif all(c["status"] == "seen" for c in checkable):
        status = "verified"
    elif any(c["status"] == "seen" for c in checkable):
        status = "partly"
    else:
        status = "not_seen"
    return {"status": status, "checks": checks, "unverified": unverified,
            "frames": len(frames), "gameplay_frames": n, "camera_frames": camera,
            "classes": {k: round(v / n, 3) for k, v in sorted(counts.items(),
                                                              key=lambda kv: -kv[1])} if n else {}}


def sample_range(source, start, end, detector, faces, size=None):
    import gamelayout
    duration = max(0.1, end - start)
    fps = min(SAMPLE_FPS, MAX_FRAMES / duration)
    frames = []
    face_kind, face_det = faces
    for _, frame in gamelayout.read_frames(source, start, duration, fps=fps, size=size):
        frames.append({"faces": gamelayout.faces_in(face_kind, face_det, frame),
                       "objects": detector.detect(frame),
                       "dark": float(frame.mean()) < 12})
    return frames


def _load(path):
    try:
        data = json.loads((path / CACHE).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def check(candidate, frames, cam_box):
    story = candidate.get("story") or {}
    text = " ".join(str(x or "") for x in (candidate.get("hook"), story.get("text"),
                                            candidate.get("reason")))
    expected = expectations(text)
    result = summarize(frames, cam_box, expected)
    result["described"] = [label for label, _ in expected]
    return result


def annotate(path, source, limit=None):
    """Check the selected stories of a project; update segments/selection."""
    import gamelayout
    import vision
    path, source = Path(path), Path(source)
    segments = json.loads((path / "segments.json").read_text(encoding="utf-8"))
    selection = json.loads((path / "selection.json").read_text(encoding="utf-8"))
    if selection.get("mode") != "story":
        return None
    if os.environ.get("CHOPIFY_VISUAL_CHECK", "1").strip().lower() in ("0", "off", "false"):
        signals = selection.setdefault("diagnostics", {}).setdefault("signals", {})
        signals["visual"] = False
        signals["visual_note"] = "visual check turned off (CHOPIFY_VISUAL_CHECK=0)"
        _write(path, segments, selection)
        return selection
    detector = vision.load_detector()
    diagnostics = selection.setdefault("diagnostics", {})
    signals = diagnostics.setdefault("signals", {})
    if detector is None or not source.is_file():
        signals["visual"] = False
        signals["visual_note"] = ("no local object model" if detector is None
                                  else "source video not available")
        for c in segments:
            c.setdefault("evidence", {})["visual"] = None
            c["visual"] = {"status": "unavailable"}
        _write(path, segments, selection)
        return selection
    size = gamelayout.probe_size(source)
    duration = float(selection.get("source_duration") or 0)
    cam = gamelayout.project_facecam(source, duration, path, size=size) if duration else None
    cam_box = gamelayout.region_box(cam["region"]) if cam and cam.get("found") else None
    faces = gamelayout.face_detector()
    cache = _load(path)
    kept, moved = [], []
    for i, c in enumerate(segments):
        if limit is not None and i >= limit:
            kept.append(c)
            continue
        key = json.dumps([VERSION, detector.name, round(c["start"], 2), round(c["end"], 2),
                          cam_box])
        frames = cache.get(key)
        if frames is None:
            frames = sample_range(source, c["start"], c["end"], detector, faces, size)
            cache[key] = frames
            (path / CACHE).write_text(json.dumps(cache), encoding="utf-8")
        result = check(c, frames, cam_box)
        c["visual"] = result
        evidence = c.setdefault("evidence", {"transcript": True})
        evidence["visual"] = result["status"]
        evidence["visual_seen"] = [x["claim"] for x in result["checks"] if x["status"] == "seen"]
        evidence["unverified"] = result["unverified"]
        described = ", ".join(f"{x['claim']} {x['status']}" for x in result["checks"])
        print(f"  Visual check {c['start']:.0f}-{c['end']:.0f}s '{c.get('hook')}': "
              f"{result['status']} ({described or 'nothing checkable described'})",
              flush=True)
        if result["status"] == "not_seen":
            moved.append(c)
        else:
            kept.append(c)
    review = selection.get("review") or []
    for c in moved:
        described = ", ".join(x["claim"] for x in c["visual"]["checks"]
                              if x["status"] == "not_seen")
        review.insert(0, {"start": c["start"], "end": c["end"], "duration": c["duration"],
                          "hook": c["hook"], "overall": c["overall"],
                          "quality": c.get("quality"), "breakdown": c.get("breakdown"),
                          "reason": c.get("reason"),
                          "why": f"not visually confirmed: the transcript describes "
                                 f"{described}, but none was detected in "
                                 f"{c['visual']['gameplay_frames']} sampled gameplay frames",
                          "candidate": c})
    selection["review"] = review
    counts = {}
    for c in segments:
        status = (c.get("visual") or {}).get("status")
        counts[status] = counts.get(status, 0) + 1
    signals["visual"] = True
    signals["visual_model"] = f"{detector.name} ({vision.NANODET_LICENSE}) + YuNet faces"
    signals["visual_note"] = ("objects detected in frames sampled at 1/s; helicopters "
                              "cannot be verified (no such class)")
    diagnostics["visual_check"] = {"checked": sum(counts.values()), "statuses": counts,
                                   "moved_to_review": len(moved)}
    if moved:
        import story
        strong = sum(1 for c in kept if c.get("quality", c["overall"]) >= story.STRONG_SCORE)
        diagnostics.update(needs_review=len(review), strong=strong, good=len(kept) - strong)
        selection["passing"] = len(kept)
    _write(path, kept, selection)
    return selection


def _write(path, segments, selection):
    (path / "segments.json").write_text(json.dumps(segments, indent=1, ensure_ascii=False),
                                        encoding="utf-8")
    (path / "selection.json").write_text(json.dumps(selection, indent=1, ensure_ascii=False),
                                         encoding="utf-8")
