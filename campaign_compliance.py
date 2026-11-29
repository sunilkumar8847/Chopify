"""Campaign compliance checker (Phase 14).

Checks one rendered campaign clip against the campaign's requirements
(approved first - see campaign_context) and writes a report next to the
project's clips (``<project>/compliance/<clip>.json``). It informs; it never
blocks discovery, editing, rendering or export, and it does not claim the
external campaign platform will accept the clip.

Statuses: pass, needs_fix, manual_check, not_specified, unable_to_verify.

How each kind of requirement is checked (every result says how):
* measured   - ffprobe/ffmpeg on the actual file: duration, aspect ratio,
               resolution, video/audio streams, a full decode for errors;
               logo presence and visible time by comparing sampled frames with
               the logo image at the box recorded at render time;
* ocr        - on-screen text read from frames (RapidOCR, when installed);
* metadata   - the post description prepared for publishing (Phase 15);
* transcript - AI-assisted checks through the AI Gateway, from the clip's
               own subtitles only (nothing visual is claimed);
* manual     - what cannot be checked reliably (context, logo covering
               action, publication conditions, platform review).
A report is tied to the clip's SHA-256 and the requirement digest; when either
changes the report is marked stale.
"""
import hashlib
import json
import re
import subprocess
import threading
import time
from pathlib import Path

import applog
import campaign_context
import campaign_requirements as cr
import campaigns
import projects

REPORT_VERSION = 1
AI_PROMPT_VERSION = 1
STATUSES = ("pass", "needs_fix", "manual_check", "not_specified", "unable_to_verify")
LABELS = {"pass": "Pass", "needs_fix": "Needs Fix", "manual_check": "Manual Check",
          "not_specified": "Not Specified", "unable_to_verify": "Unable to Verify"}
MEASURED = ("discovery.min_duration", "discovery.max_duration", "editing.aspect_ratio",
            "editing.resolution", "editing.logo", "editing.logo_duration",
            "editing.logo_position", "editing.captions", "publication.hashtags",
            "publication.mentions", "editing.intro_outro")
MANUAL_ALWAYS = ("publication.deadline", "publication.availability",
                 "publication.eligibility", "publication.privacy", "publication.platforms",
                 "identity.sources", "editing.style", "editing.branding",
                 "restrictions.copyright", "restrictions.presentation")
CHECK_WHEN_UNSPECIFIED = (("discovery.max_duration", "Maximum clip duration"),
                          ("discovery.min_duration", "Minimum clip duration"),
                          ("editing.aspect_ratio", "Aspect ratio"),
                          ("editing.logo", "Logo"), ("editing.captions", "Captions"),
                          ("publication.hashtags", "Required hashtags"),
                          ("publication.mentions", "Required mentions"))
TOLERANCE = 0.3
AI_SYSTEM = (
    "You check whether a short video clip follows a campaign's requirements, using ONLY "
    "the clip's transcript (you cannot see the video). For each requirement id answer:\n"
    "- verdict: pass (the transcript clearly shows it is met), fail (the transcript "
    "clearly shows it is not met), uncertain (the transcript is not enough);\n"
    "- explanation: one sentence;\n"
    "- evidence: an exact quote from the transcript, or an empty string.\n"
    "Never guess about visuals. Prefer uncertain when the transcript does not settle it.")
AI_SCHEMA = {"type": "object", "required": ["results"], "properties": {"results": {
    "type": "array", "items": {"type": "object",
                               "required": ["id", "verdict", "explanation", "evidence"],
                               "properties": {"id": {"type": "string"},
                                              "verdict": {"type": "string",
                                                          "enum": ["pass", "fail", "uncertain"]},
                                              "explanation": {"type": "string"},
                                              "evidence": {"type": "string"}}}}}}


class ComplianceError(campaigns.CampaignError):
    pass


# ------------------------------------------------------------------ media

def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def probe(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration:stream=codec_type,codec_name,width,height,sample_aspect_ratio",
             "-of", "json", str(path)], capture_output=True, text=True, check=True).stdout
        data = json.loads(out)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        return {"ok": False, "error": f"ffprobe could not read the file: {exc}"}
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    return {"ok": video is not None and duration > 0, "duration": round(duration, 3),
            "width": video and video.get("width"), "height": video and video.get("height"),
            "video_codec": video and video.get("codec_name"),
            "audio_codec": audio and audio.get("codec_name"), "has_audio": audio is not None,
            "error": None if video is not None else "No video stream."}


def decode_errors(path):
    proc = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"],
                          capture_output=True, text=True)
    lines = [l for l in (proc.stderr or "").splitlines() if l.strip()]
    return proc.returncode, lines


def frame(path, at, width=None):
    import cv2
    import numpy as np
    vf = ["-vf", f"scale={width}:-2"] if width else []
    proc = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{at:.3f}", "-i", str(path),
                           "-frames:v", "1", *vf, "-f", "image2pipe", "-vcodec", "png", "-"],
                          capture_output=True)
    if not proc.stdout:
        return None
    return cv2.imdecode(np.frombuffer(proc.stdout, np.uint8), cv2.IMREAD_COLOR)


def load_logo(path, w, h):
    """(BGR, mask) of the logo scaled to the rendered box; mask = opaque pixels."""
    import cv2
    import numpy as np
    data = np.fromfile(str(path), dtype=np.uint8)
    image = cv2.imdecode(data, cv2.IMREAD_UNCHANGED) if data.size else None
    if image is None:
        return None
    image = cv2.resize(image, (w, h), interpolation=cv2.INTER_AREA)
    if image.ndim == 2:
        image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGRA)
    if image.shape[2] == 3:
        alpha = np.full(image.shape[:2], 255, np.uint8)
    else:
        alpha = image[:, :, 3]
    mask = alpha >= 250
    # ignore the edge of every shape (scaling/compression blur)
    mask = cv2.erode(mask.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)
    return image[:, :, :3], mask


def logo_presence(path, box, logo_file, duration, samples=10, opacity=100):
    """[(time, present)] - frames compared with the logo at its recorded box."""
    import numpy as np
    logo = load_logo(logo_file, box["w"], box["h"])
    if logo is None:
        return None, "The logo file could not be read."
    bgr, mask = logo
    if mask.sum() < 20:
        return None, "The logo has too few opaque pixels to recognise."
    out = []
    for i in range(samples):
        at = duration * (i + 0.5) / samples
        img = frame(path, at)
        if img is None:
            continue
        region = img[box["y"]: box["y"] + box["h"], box["x"]: box["x"] + box["w"]]
        if region.shape[:2] != mask.shape:
            return None, "The recorded logo box is outside the frame."
        diff = np.abs(region.astype(int) - bgr.astype(int))[mask].mean()
        out.append((round(at, 2), bool(diff < (35 if opacity >= 90 else 70))))
    return out, None


class Reader:
    """OCR (RapidOCR) over full-resolution frames; None when unavailable."""

    def __init__(self):
        try:
            import scenes
            self.engine = scenes.OCR().engine
        except Exception:                                   # noqa: BLE001 - optional
            self.engine = None

    def read(self, path, at):
        if self.engine is None:
            return None
        img = frame(path, at)
        if img is None:
            return ""
        result, _ = self.engine(img)
        return " ".join(item[1] for item in (result or []))


def _norm(text):
    return re.sub(r"[^a-z0-9#@]+", " ", str(text).lower()).strip()


def _token_found(token, text):
    t = _norm(token)
    bare = t.lstrip("#@").strip()
    return bool(t) and (t in text or (bare and re.search(rf"(^|\s)[#@]?{re.escape(bare)}($|\s)",
                                                         text)))


def srt_text(path):
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    lines = [l.strip() for l in raw.splitlines()
             if l.strip() and not l.strip().isdigit() and "-->" not in l]
    return " ".join(lines)


def srt_cues(path):
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    cues = []
    for block in re.split(r"\n\s*\n", raw.strip()):
        m = re.search(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)", block)
        if m:
            a = int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]) + int(m[4]) / 1000
            b = int(m[5]) * 3600 + int(m[6]) * 60 + int(m[7]) + int(m[8]) / 1000
            text = " ".join(l for l in block.splitlines()[2:] if l.strip())
            cues.append((a, b, text))
    return cues


# ------------------------------------------------------------- checking

def _result(req, status, explanation, method, evidence=None, fix=None, category=None,
            label=None):
    return {"requirement_id": req["id"] if req else None,
            "category": category or req["category"],
            "label": label or cr.CATEGORIES.get(category or req["category"], ""),
            "instruction": req["instruction"] if req else None,
            "quote": req.get("quote") if req else None,
            "type": req["type"] if req else None,
            "declared_verification": req["verification"] if req else None,
            "applies_to": req.get("applies_to") if req else [],
            "status": status, "status_label": LABELS[status], "method": method,
            "explanation": explanation, "evidence": evidence or [], "fix": fix}


def _description(publication):
    if not publication:
        return None
    meta = publication.get("metadata") or {}
    return " ".join(str(meta.get(k) or "") for k in ("title", "description")) + " " + " ".join(
        "#" + str(h).lstrip("#") for h in meta.get("hashtags") or [])


def check(root, campaign_id, project_id, clip_name, generate=None, publication=None,
          reader=None, progress=None):
    """Run every check for one clip and save the report."""
    path = projects.project_path(root, project_id)
    state = projects.read_project(path)
    if (state.get("campaign") or {}).get("id") != campaign_id:
        raise ComplianceError("This project is not linked to the campaign.")
    clip = (path / "clips" / str(clip_name)).resolve()
    if clip.parent != (path / "clips").resolve() or clip.suffix != ".mp4":
        raise ComplianceError("Choose a rendered clip.")
    ctx = campaign_context.load(campaign_id)
    meta = {}
    meta_file = clip.with_suffix(".meta.json")
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except ValueError:
            meta = {}
    results, notes = [], list(ctx["notes"])
    started = time.time()

    def step(text):
        if progress:
            progress(text)

    if not clip.is_file():
        raise ComplianceError("The clip file is missing.")
    step("Reading the video")
    digest = sha256(clip)
    media = probe(clip)
    render = meta.get("render") or {}
    campaign_meta = meta.get("campaign") or {}
    if campaign_meta and campaign_meta.get("campaign_id") != campaign_id:
        notes.append("This clip was rendered for another campaign.")
    integrity = {"probe": media}
    if media["ok"]:
        code, errors = decode_errors(clip)
        integrity.update(decode_returncode=code, decode_errors=errors[:5])
    # ffmpeg can exit 0 on a truncated file while printing decode errors.
    ok_media = (media["ok"] and not integrity.get("decode_returncode")
                and not integrity.get("decode_errors"))
    results.append(_result(None, "pass" if ok_media and media["has_audio"] else "needs_fix",
                           ("The video and audio decode without errors." if ok_media
                            and media["has_audio"] else
                            "The clip has no audio track." if ok_media else
                            f"The file is damaged or unreadable: "
                            f"{media.get('error') or '; '.join(integrity.get('decode_errors') or [])}"),
                           "measured",
                           [f"{media.get('width')}x{media.get('height')}, "
                            f"{media.get('duration')} s, video {media.get('video_codec')}, "
                            f"audio {media.get('audio_codec') or 'none'}"],
                           None if ok_media and media["has_audio"] else
                           "Render the clip again; if it fails again, check the source video.",
                           category="media.integrity", label="Video and audio integrity"))
    duration = media.get("duration") or 0

    # ------------------------------------------------ requirement by requirement
    reqs = list(ctx["requirements"])            # platform-scoped rows show their scope
    handled = set()
    reader = reader if reader is not None else Reader()
    text_cache = {}

    def ocr(at):
        if at not in text_cache:
            text_cache[at] = reader.read(clip, at) if reader and reader.engine else None
        return text_cache[at]

    description = _description(publication)
    settings = campaign_meta.get("settings") or {}
    for r in reqs:
        cat = r["category"]
        if r["type"] == "info":
            continue
        if cat in ("discovery.min_duration", "discovery.max_duration"):
            handled.add(r["id"])
            if cr.not_a_duration(r):
                results.append(_result(r, "unable_to_verify", "This requirement reads like a "
                                       "percentage or engagement target, not a clip length; "
                                       "it cannot be checked on the video file.", "measured",
                                       fix="Change the requirement's category in the "
                                       "campaign's Requirements tab."))
                continue
            if not isinstance(r["value"], (int, float)):
                results.append(_result(r, "unable_to_verify", "The requirement has no "
                                       "number of seconds.", "measured",
                                       fix="Edit the requirement's value (in seconds)."))
                continue
            limit = float(r["value"])
            good = (duration >= limit - TOLERANCE if cat.endswith("min_duration")
                    else duration <= limit + TOLERANCE)
            results.append(_result(r, "pass" if good and media["ok"] else "needs_fix",
                                   f"The clip is {duration:.1f} s; the "
                                   f"{'minimum' if 'min' in cat else 'maximum'} is {limit:g} s.",
                                   "measured", [f"ffprobe duration {duration:.2f} s"],
                                   None if good else
                                   f"Choose a {'longer' if 'min' in cat else 'shorter'} candidate "
                                   "or adjust the clip times, then render again."))
        elif cat == "editing.aspect_ratio":
            handled.add(r["id"])
            w, h = media.get("width"), media.get("height")
            m = re.fullmatch(r"(\d+):(\d+)", str(r["value"]))
            if not (w and h and m):
                results.append(_result(r, "unable_to_verify",
                                       "The aspect ratio could not be compared.", "measured"))
                continue
            good = abs(w / h - int(m[1]) / int(m[2])) < 0.01
            results.append(_result(r, "pass" if good else "needs_fix",
                                   f"The clip is {w}x{h}; required {r['value']}.", "measured",
                                   [f"ffprobe {w}x{h}"], None if good else
                                   f"Set the aspect ratio to {r['value']} in Edit & brand and "
                                   "render again."))
        elif cat == "editing.resolution":
            handled.add(r["id"])
            w, h = media.get("width"), media.get("height")
            m = re.fullmatch(r"(\d+)x(\d+)", str(r["value"]))
            p = re.fullmatch(r"(\d+)p", str(r["value"]))
            if m:
                good = (w, h) == (int(m[1]), int(m[2]))
            elif p and w and h:
                good = min(w, h) >= int(p[1])
            else:
                results.append(_result(r, "unable_to_verify", f"Resolution '{r['value']}' "
                                       "could not be compared.", "measured"))
                continue
            results.append(_result(r, "pass" if good else "needs_fix",
                                   f"The clip is {w}x{h}; required {r['value']}.", "measured",
                                   [f"ffprobe {w}x{h}"], None if good else
                                   f"Set the resolution to {r['value']} in Edit & brand and "
                                   "render again."))
        elif cat in ("editing.logo", "editing.logo_duration", "editing.logo_position"):
            handled.add(r["id"])
            results.append(_logo_result(r, clip, render, ctx, duration, settings))
        elif cat == "editing.captions":
            handled.add(r["id"])
            results.append(_captions_result(r, clip, ocr, duration))
        elif cat in ("publication.hashtags", "publication.mentions"):
            handled.add(r["id"])
            results.append(_text_result(r, clip, render, settings, description, ocr))
        elif cat == "editing.intro_outro":
            handled.add(r["id"])
            placed = [o for o in render.get("overlays") or [] if o["kind"] in ("intro", "outro")]
            if not placed:
                results.append(_result(r, "needs_fix", "No intro or outro text was rendered.",
                                       "metadata", fix="Set the intro/outro text in Edit & "
                                       "brand and render again."))
            else:
                seen = []
                for o in placed:
                    text = ocr(min(duration - 0.1, (o["start"] + o["end"]) / 2))
                    if text is not None:
                        seen.append((o, _token_found(o["text"].split()[0], _norm(text))))
                if not seen:
                    results.append(_result(r, "manual_check", "The intro/outro text was "
                                           "rendered; OCR is not available to read it back, "
                                           "and whether it meets the requirement needs a "
                                           "person.", "metadata",
                                           [f"{o['kind']}: \"{o['text']}\" {o['start']}-{o['end']} s"
                                            for o in placed]))
                else:
                    results.append(_result(r, "manual_check", "Intro/outro text is in the video "
                                           "(read back by OCR). Check it matches what the "
                                           "requirement asks for.", "ocr",
                                           [f"{o['kind']}: \"{o['text']}\" "
                                            f"{'read' if found else 'not read'} by OCR"
                                            for o, found in seen]))
        elif cat in MANUAL_ALWAYS or r["verification"] == "manual":
            handled.add(r["id"])
            results.append(_result(r, "manual_check", _manual_reason(cat), "manual"))
    # AI-assisted (transcript only)
    ai_reqs = [r for r in reqs if r["id"] not in handled and r["type"] != "info"]
    if ai_reqs:
        step("Checking content against the transcript")
        results += _ai_results(path, clip, digest, ai_reqs, generate, notes)
    # Not specified
    for category, label in CHECK_WHEN_UNSPECIFIED:
        if not campaign_context.by_category(ctx, category):
            results.append(_result(None, "not_specified", "The requirements do not specify "
                                   "this; Chopify's defaults were used.", "none",
                                   category=category, label=label))
    info = [{"id": r["id"], "category": r["category"], "instruction": r["instruction"]}
            for r in reqs if r["type"] == "info"]
    counts = {s: sum(x["status"] == s for x in results) for s in STATUSES}
    overall = ("needs_fix" if counts["needs_fix"] else
               "manual_check" if counts["manual_check"] or counts["unable_to_verify"] else
               "pass")
    report = {"version": REPORT_VERSION, "campaign_id": campaign_id, "project_id": project_id,
              "clip": clip.name, "sha256": digest, "size": clip.stat().st_size,
              "mtime": clip.stat().st_mtime, "requirements_digest": ctx["digest"],
              "requirements_source": ctx["source"], "requirements_version": ctx["version"],
              "settings_digest": campaign_meta.get("settings_digest"),
              "publication_digest": _pub_digest(publication), "created": time.time(),
              "seconds": round(time.time() - started, 1), "overall": overall,
              "overall_label": {"pass": "Pass", "needs_fix": "Needs Fix",
                                "manual_check": "Needs manual checks"}[overall],
              "counts": counts, "results": results, "informational": info,
              "integrity": integrity, "notes": notes,
              "disclaimer": "An internal quality check against the saved requirements. It "
                            "does not guarantee acceptance by the campaign platform."}
    folder = path / "compliance"
    folder.mkdir(exist_ok=True)
    campaigns._write_json(folder / f"{clip.stem}.json", report)
    applog.info("campaign.compliance", f"Compliance check: {report['overall_label']}",
                campaign=campaign_id, project_id=project_id, clip=clip.name, **counts)
    return report


def _pub_digest(publication):
    if not publication:
        return None
    meta = publication.get("metadata") or {}
    return hashlib.sha256(json.dumps([meta.get("title"), meta.get("description"),
                                      meta.get("hashtags")], default=str).encode()).hexdigest()[:16]


def _manual_reason(category):
    return {
        "publication.deadline": "Publication deadlines are met when you publish; record the "
                                "publication date in tracking.",
        "publication.availability": "How long the post stays up can only be checked on the "
                                    "platform over time.",
        "publication.eligibility": "Account and audience eligibility depends on your account.",
        "publication.privacy": "Visibility is chosen when publishing; check it on the platform.",
        "publication.platforms": "Where the clip is posted is your publishing choice.",
        "identity.sources": "Check the source video is one of the permitted sources.",
        "editing.style": "Editing style and pacing need a person's judgement.",
        "editing.branding": "Visual branding needs a person's judgement.",
        "restrictions.copyright": "Credit and copyright conditions need a person's check.",
        "restrictions.presentation": "Presentation style needs a person's judgement.",
    }.get(category, "This requirement cannot be checked automatically; a person must check it.")


def _logo_result(r, clip, render, ctx, duration, settings):
    box = render.get("logo")
    cat = r["category"]
    if not box:
        return _result(r, "needs_fix", "The clip was rendered without a logo (render "
                       "metadata).", "metadata", fix="Upload a logo, switch the logo on in "
                       "Edit & brand and render again.")
    logo_id = ctx["campaign"].get("logo")
    try:
        logo_path, record = campaigns.asset_path(ctx["id"], logo_id) if logo_id else (None, None)
    except campaigns.CampaignError:
        logo_path, record = None, None
    if not logo_path or (box.get("sha256") and record and box["sha256"] != record["sha256"]):
        return _result(r, "unable_to_verify", "The campaign's current logo is not the one used "
                       "for this clip, so it cannot be compared.", "measured",
                       fix="Render the clip again with the current logo.")
    samples, problem = logo_presence(clip, box, logo_path, duration,
                                     opacity=box.get("opacity", 100))
    if problem:
        return _result(r, "unable_to_verify", problem, "measured")
    present = [t for t, ok in samples if ok]
    seconds = duration * len(present) / max(1, len(samples))
    evidence = [f"logo seen in {len(present)} of {len(samples)} sampled frames "
                f"({', '.join(f'{t:g}s' for t, _ in samples)})",
                f"box x={box['x']} y={box['y']} {box['w']}x{box['h']} ({box.get('position')})"]
    if cat == "editing.logo_position":
        return _result(r, "manual_check" if present else "needs_fix",
                       (f"The logo is at {box.get('position')} (measured in the frames). Check "
                        "this matches the requirement and that it does not cover important "
                        "action." if present else "The logo was not found in the frames."),
                       "measured", evidence, None if present else
                       "Check the logo settings in Edit & brand and render again.")
    if cat == "editing.logo_duration" and isinstance(r["value"], (int, float)):
        good = seconds >= float(r["value"]) - duration / max(1, len(samples))
        return _result(r, "pass" if good else "needs_fix",
                       f"The logo is visible for about {seconds:.1f} s; required "
                       f"{r['value']:g} s.", "measured", evidence, None if good else
                       "Show the logo for longer (Logo shown / seconds in Edit & brand) and "
                       "render again.")
    whole = cat == "editing.logo_duration" or re.search(
        r"whole|entire|throughout|all times|always|every frame", r["instruction"], re.I)
    if whole:
        good = len(present) == len(samples)
        return _result(r, "pass" if good else "needs_fix",
                       f"The logo is visible in {len(present)} of {len(samples)} sampled "
                       "frames across the clip.", "measured", evidence, None if good else
                       "Set 'Logo shown' to whole clip in Edit & brand and render again.")
    return _result(r, "pass" if present else "needs_fix",
                   "The logo is in the video." if present else "The logo was not found.",
                   "measured", evidence, None if present else
                   "Check the logo settings in Edit & brand and render again.")


def _captions_result(r, clip, ocr, duration):
    cues = srt_cues(clip.with_suffix(".srt"))
    if not cues:
        return _result(r, "needs_fix", "No captions were found for this clip.", "measured",
                       fix="Render the clip with captions (the clip's subtitle file is "
                       "missing or empty).")
    mid = next((c for c in cues if c[1] - c[0] >= 0.3), cues[0])
    at = min(max(0.0, (mid[0] + mid[1]) / 2), max(0.0, duration - 0.1))
    text = ocr(at)
    evidence = [f"{len(cues)} subtitle cues", f"cue at {at:.1f} s: \"{mid[2]}\""]
    if text is None:
        return _result(r, "manual_check", "Captions exist (subtitle file); burned-in text could "
                       "not be read back because OCR is not installed.", "metadata", evidence)
    words = [w for w in _norm(mid[2]).split() if len(w) > 2]
    seen = [w for w in words if w in _norm(text)]
    good = bool(words) and len(seen) >= max(1, len(words) // 2)
    evidence.append(f"OCR read: \"{text[:120]}\"")
    if good:
        return _result(r, "manual_check" if re.search(r"style|font|colou?r|size", r["instruction"],
                                                       re.I) else "pass",
                       "Burned-in captions were read back from the video.", "ocr", evidence)
    return _result(r, "unable_to_verify", "Subtitles exist, but OCR could not read the "
                   "caption on screen (this happens with stylised fonts).", "ocr", evidence)


def _text_result(r, clip, render, settings, description, ocr):
    values = r["value"] if isinstance(r["value"], list) else str(r["value"]).split()
    values = [str(v) for v in values if str(v).strip()]
    kind = "hashtags" if r["category"].endswith("hashtags") else "mentions"
    where = ((settings.get("text") or {}).get(f"{kind}_in")) or "description"
    if where == "video":
        banners = [o for o in render.get("overlays") or [] if o["kind"] == "banner"]
        if not banners:
            return _result(r, "needs_fix", f"The {kind} are meant to be in the video, but no "
                           "on-screen text was rendered.", "metadata",
                           fix="Add them to On-screen text in Edit & brand and render again.")
        rendered = _norm(" ".join(o["text"] for o in banners))
        missing_cfg = [v for v in values if not _token_found(v, rendered)]
        text = ocr(min(2.0, (banners[0]["end"] or 2.0) / 2))
        if text is None:
            status = "needs_fix" if missing_cfg else "unable_to_verify"
            return _result(r, status, ("Missing from the on-screen text: " + ", ".join(missing_cfg))
                           if missing_cfg else "The on-screen text contains them (render "
                           "metadata); OCR is not available to read the video.", "metadata",
                           [f"on-screen text: \"{banners[0]['text']}\""],
                           "Add them to On-screen text and render again." if missing_cfg else None)
        read = _norm(text)
        missing = [v for v in values if not _token_found(v, read)]
        return _result(r, "pass" if not missing else "needs_fix",
                       "Read on screen: " + ", ".join(values) if not missing else
                       "Not read on screen: " + ", ".join(missing), "ocr",
                       [f"OCR read: \"{text[:160]}\""], None if not missing else
                       "Make the on-screen text larger or add the missing items, then render "
                       "again.")
    if description is None:
        return _result(r, "unable_to_verify", f"The {kind} belong in the post description, "
                       "which has not been prepared yet.", "metadata",
                       fix="Prepare the publishing metadata (Publish), then check again.")
    missing = [v for v in values if not _token_found(v, _norm(description))]
    return _result(r, "pass" if not missing else "needs_fix",
                   ("The post description contains " + ", ".join(values)) if not missing else
                   "Missing from the post description: " + ", ".join(missing), "metadata",
                   [f"description: \"{description[:200]}\""], None if not missing else
                   "Add " + ", ".join(missing) + " to the post description in Publish.")


def _ai_results(path, clip, digest, reqs, generate, notes):
    transcript = srt_text(clip.with_suffix(".srt"))
    if not transcript:
        return [_result(r, "unable_to_verify", "There is no transcript of this clip to check "
                        "against.", "transcript") for r in reqs]
    ids = {f"R{n}": r for n, r in enumerate(reqs, 1)}
    prompt = ("Clip transcript:\n<<<\n" + transcript[:6000] + "\n>>>\n\nRequirements:\n"
              + "\n".join(f"{k} [{'MUST' if r['type'] == 'hard' else 'prefer'}] "
                          f"{r['category'].split('.', 1)[1]}: {r['instruction'][:300]}"
                          for k, r in ids.items()))
    key = hashlib.sha256(json.dumps([AI_PROMPT_VERSION, digest, prompt]).encode()).hexdigest()[:24]
    cache_path = path / "compliance" / "ai_cache.json"
    cache = cr._read(cache_path) if cache_path.exists() else {}
    cache = cache or {}
    answer = cache.get(key)
    if answer is None:
        try:
            answer = (generate or _gateway)(AI_SYSTEM, prompt, AI_SCHEMA)
        except Exception as exc:                            # noqa: BLE001 - reported
            notes.append(f"AI-assisted checks could not run: {exc}")
            return [_result(r, "unable_to_verify", f"The AI check could not run: {exc}",
                            "transcript", fix="Try the check again later (AI quota or "
                            "connection).") for r in reqs]
        if not isinstance(answer, dict) or not isinstance(answer.get("results"), list):
            notes.append("The AI returned an unusable answer for the content checks.")
            return [_result(r, "unable_to_verify", "The AI answer was malformed.",
                            "transcript") for r in reqs]
        cache[key] = answer
        path.joinpath("compliance").mkdir(exist_ok=True)
        campaigns._write_json(cache_path, cache)
    by_id = {str(a.get("id")).strip().upper(): a for a in answer["results"] if isinstance(a, dict)}
    out = []
    for k, r in ids.items():
        a = by_id.get(k)
        if not a or a.get("verdict") not in ("pass", "fail", "uncertain"):
            out.append(_result(r, "unable_to_verify", "The AI gave no verdict for this "
                               "requirement.", "transcript"))
            continue
        quote = str(a.get("evidence") or "").strip()
        found = quote and cr.find_quote(transcript, quote)
        evidence = [f"transcript: \"{transcript[found[0]:found[1]]}\""] if found else []
        verdict = a["verdict"]
        explanation = str(a.get("explanation") or "")[:300]
        if verdict in ("pass", "fail") and not found:
            verdict = "uncertain"
            explanation += " (The AI's quotation was not found in the transcript.)"
        status = {"pass": "pass", "fail": "needs_fix", "uncertain": "unable_to_verify"}[verdict]
        out.append(_result(r, status, explanation + " Checked from the transcript only; the "
                           "picture was not inspected.", "transcript", evidence,
                           "Choose a candidate that shows this (Discover) and render it."
                           if status == "needs_fix" else None))
    return out


def _gateway(system, user, schema):
    from ai import gateway
    route = campaign_context.cr._route()
    return gateway.get().generate(system, user, schema=schema, route=route, reasoning="low",
                                  max_output_tokens=2000).data


# ---------------------------------------------------------------- reports

def report(root, campaign_id, project_id, clip_name, publication=None):
    """The saved report with a ``stale`` flag (None if never checked)."""
    path = projects.project_path(root, project_id)
    clip = path / "clips" / str(clip_name)
    data = cr._read(path / "compliance" / f"{Path(str(clip_name)).stem}.json") \
        if (path / "compliance" / f"{Path(str(clip_name)).stem}.json").exists() else None
    if not data or data.get("campaign_id") != campaign_id:
        return None
    reasons = []
    if not clip.is_file():
        reasons.append("The clip file is missing.")
    elif clip.stat().st_size != data["size"] or abs(clip.stat().st_mtime - data["mtime"]) > 1e-3:
        if sha256(clip) != data["sha256"]:
            reasons.append("The clip changed after this check.")
    try:
        ctx = campaign_context.load(campaign_id)
        if ctx["digest"] != data["requirements_digest"]:
            reasons.append("The campaign requirements changed after this check.")
    except campaigns.CampaignError:
        reasons.append("The campaign could not be loaded.")
    if publication is not None and _pub_digest(publication) != data.get("publication_digest"):
        reasons.append("The post description changed after this check.")
    return {**data, "stale": bool(reasons), "stale_reasons": reasons}


# ------------------------------------------------------------------- jobs

_jobs, _jobs_lock = {}, threading.Lock()


def job(project_id, clip_name):
    with _jobs_lock:
        return dict(_jobs.get((project_id, clip_name)) or {}) or None


def start(root, campaign_id, project_id, clip_name, publication=None, generate=None):
    """Run ``check`` in the background (Studio polls ``job``)."""
    key = (project_id, str(clip_name))
    with _jobs_lock:
        if (_jobs.get(key) or {}).get("status") == "running":
            raise ComplianceError("This clip is already being checked.")
        _jobs[key] = {"status": "running", "message": "Starting", "started": time.time()}

    def progress(text):
        with _jobs_lock:
            _jobs[key]["message"] = text

    def run():
        try:
            result = check(root, campaign_id, project_id, clip_name, generate=generate,
                           publication=publication, progress=progress)
            with _jobs_lock:
                _jobs[key].update(status="done", message=result["overall_label"],
                                  finished=time.time())
        except Exception as exc:                            # noqa: BLE001 - reported
            applog.warning("campaign.compliance", "Compliance check failed", exc=exc,
                           project_id=project_id, clip=str(clip_name))
            with _jobs_lock:
                _jobs[key].update(status="failed", message=str(exc), finished=time.time())

    threading.Thread(target=run, daemon=True, name=f"compliance-{project_id}").start()
    return job(project_id, str(clip_name))
