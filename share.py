"""Share & Export: one place to send a rendered clip to YouTube, Instagram,
TikTok and X.

* **YouTube** is the only platform Chopify can publish to. Sharing to YouTube
  reuses the existing approval-gated upload queue (``youtube_upload``):
  preparing creates or reuses the clip's upload *draft*; the upload itself
  still starts only from the existing "Upload to YouTube..." approval. There
  is no second upload mechanism here.
* **Instagram, TikTok, X** have no integration, so Chopify prepares a
  ready-to-upload **package** per platform: caption text, hashtags, cover
  image, metadata and instructions, next to the rendered video (the same MP4
  is reused, never re-rendered or copied). A package is "Ready to upload" -
  never "Published": Chopify cannot see what happens after you post it.

Records live in ``<project>/share/share.json`` (kept by storage cleanup);
package folders are ``<project>/share/<clip>/<platform>/``. Campaign
publishing (``campaign_publish``) keeps its own tracking and is unchanged.

Platform text rules come from the platforms' own documentation (see
``PLATFORMS[...]["source"]``). They are reported as warnings ("Needs
attention"); Chopify never shortens or edits your text to fit.
"""
import json
import re
import shutil
import threading
import time
import unicodedata
from pathlib import Path

import projects
import publish_meta
import youtube_upload

PLATFORMS = {
    "youtube": {
        "name": "YouTube", "mode": "api",
        "summary": "Uploads through your connected channel after you approve it.",
        "after": "Creates an upload draft. Nothing is uploaded until you press "
                 "Upload to YouTube and confirm.",
        "rules": [f"Title up to {publish_meta.TITLE_MAX} characters",
                  "Description up to 5,000 bytes"],
        "source": "https://developers.google.com/youtube/v3/docs/videos#properties",
    },
    "instagram": {
        "name": "Instagram", "mode": "manual",
        "summary": "Ready-to-upload package: caption, hashtags, cover and instructions.",
        "after": "Manual fallback: a package to post yourself in the Instagram app. "
                 "Direct publishing is under Publish.",
        "caption_max": 2200, "hashtags_max": 30, "mentions_max": 20,
        "rules": ["Caption up to 2,200 characters (counted in UTF-16 units, so an "
                  "emoji counts 2: never under the real count)",
                  "Up to 30 hashtags", "Up to 20 @mentions"],
        "upload_url": "https://www.instagram.com/",
        "source": "https://developers.facebook.com/docs/instagram-platform/"
                  "instagram-graph-api/reference/ig-user/media/",
    },
    "tiktok": {
        "name": "TikTok", "mode": "manual",
        "summary": "Ready-to-upload package: caption, hashtags, cover and instructions.",
        "after": "Manual export: Chopify does not publish to TikTok. Upload the video "
                 "yourself in TikTok with the caption from the package.",
        "how_to": ["On a computer: open https://www.tiktok.com/upload, sign in, choose "
                   "Select video and pick the video file above.",
                   "On the phone: copy the video to the phone, open TikTok, tap +, then "
                   "Upload, and pick it.",
                   "Paste caption.txt into the description.",
                   "Choose Who can watch this video, and whether comments, Duet and "
                   "Stitch are allowed.",
                   "If the video promotes a brand, product or service, turn on Disclose "
                   "video content and pick Your brand or Branded content.",
                   "Check the preview, then tap Post. TikTok may ask you to confirm its "
                   "music usage terms."],
        "caption_max": 2200, "count": "utf16",
        "rules": ["Caption up to 2,200 UTF-16 units (an emoji counts 2)"],
        "upload_url": "https://www.tiktok.com/upload",
        "source": "https://developers.tiktok.com/doc/content-posting-api-reference-direct-post",
    },
    "x": {
        "name": "X", "mode": "manual",
        "summary": "Ready-to-post package: post text, hashtags, cover and instructions.",
        "after": "Manual fallback: a package to post yourself on X. Direct publishing "
                 "is under Publish.",
        "text_max": 280, "video_max_seconds": 20 * 60, "video_max_bytes": 8 * 1024 ** 3,
        "rules": ["Post text up to 280 weighted characters for standard accounts "
                  "(links count 23; Latin and Indian scripts 1; emoji and CJK 2). "
                  "Longer posts need X Premium and are not assumed",
                  "Video posts up to 20 min and 8 GB for standard accounts "
                  "(X Premium allows more; not assumed)"],
        "upload_url": "https://x.com/compose/post",
        "source": "https://docs.x.com/x-api/media/introduction ; "
                  "https://docs.x.com/fundamentals/counting-characters",
    },
}
MANUAL = tuple(k for k, v in PLATFORMS.items() if v["mode"] == "manual")

STATUSES = ("not_prepared", "preparing", "ready", "queued", "uploading", "stalled", "processing",
            "published", "rate_limited", "retry_scheduled", "failed", "needs_attention")
LABELS = {"not_prepared": "Not prepared", "preparing": "Preparing",
          "ready": "Ready to upload", "queued": "Queued", "uploading": "Uploading",
          "stalled": "No progress", "processing": "Processing", "published": "Published",
          "rate_limited": "Waiting for the daily limit", "retry_scheduled": "Retry scheduled",
          "failed": "Failed", "needs_attention": "Needs attention"}

RECORDS = "share.json"
_lock = threading.Lock()


class ShareError(ValueError):
    pass


# ------------------------------------------------------------------ files

def folder(path):
    return Path(path) / "share"


def _records(path):
    file = folder(path) / RECORDS
    try:
        data = json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}
    except (OSError, ValueError):
        data = {}
    return data.get("clips") if isinstance(data.get("clips"), dict) else {}


def _save(path, clips):
    projects.atomic_json(folder(path) / RECORDS, {"version": 1, "clips": clips})


def clip_file(root, project_id, clip_name):
    """(project folder, rendered clip) or ShareError: final clips only."""
    path = projects.project_path(root, project_id)
    clip = (path / "clips" / str(clip_name or "")).resolve()
    if (clip.parent != (path / "clips").resolve() or clip.suffix != ".mp4"
            or clip.name.startswith("_") or not clip.is_file()):
        raise ShareError("Choose a rendered clip (not a draft preview).")
    return path, clip


def _clip_meta(clip):
    file = clip.with_suffix(".meta.json")
    try:
        return json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}
    except (OSError, ValueError):
        return {}


# ------------------------------------------------------------------- text

def _upload_for(uploads, clip):
    for entry in (uploads.entries() if uploads else []):
        if entry.get("file") == str(clip) and entry.get("state") != "cancelled":
            return entry
    return None


def default_text(path, clip, uploads=None, info=None):
    """Title, caption and hashtags to start from: the clip's YouTube draft
    (what you already edited there) or Chopify's rule-based draft (no AI call)."""
    entry = _upload_for(uploads, clip)
    if entry and entry.get("metadata"):
        meta = entry["metadata"]
        source = "youtube_draft"
    else:
        meta = publish_meta.fallback(info or {})
        source = "rules"
    hashtags = [str(h).lstrip("#") for h in meta.get("hashtags") or []
                if str(h).lstrip("#").lower() != "shorts"]     # YouTube-only tag
    caption = str(meta.get("description") or "")
    caption = re.sub(r"(?im)^\s*(#\w+\s*)+$", "", caption)       # its hashtag line
    caption = re.sub(r"(?i)\s*#shorts\b", "", caption).strip()
    return {"title": str(meta.get("title") or clip.stem), "caption": caption,
            "hashtags": hashtags, "source": source}


def clean_text(text, fallback):
    if text is None:
        return fallback
    if not isinstance(text, dict):
        raise ShareError("Post text must be an object.")
    title = str(text.get("title", fallback["title"]) or "").strip()
    caption = str(text.get("caption", fallback["caption"]) or "").strip()
    raw = text.get("hashtags", fallback["hashtags"])
    if isinstance(raw, str):
        raw = raw.split()
    if not isinstance(raw, list):
        raise ShareError("Hashtags must be a list or space-separated text.")
    hashtags = []
    for tag in raw:
        tag = clean_hashtag(tag)
        if tag and tag.lower() not in {h.lower() for h in hashtags}:
            hashtags.append(tag)
    if publish_meta.devanagari_fields({"title": title,
                                       "description": caption + " " + " ".join(hashtags)}):
        raise ShareError("Output policy: write the post text in Roman letters "
                         "(Hinglish), not Devanagari.")
    if not title:
        raise ShareError("A title is required.")
    edited = (title, caption, [h.lower() for h in hashtags]) != (
        fallback["title"], fallback["caption"], [h.lower() for h in fallback["hashtags"]])
    return {"title": title, "caption": caption, "hashtags": hashtags,
            "source": "edited" if edited else fallback.get("source")}


def post_text(platform, text):
    """The text to paste on one platform (hashtags at the end)."""
    tags = " ".join("#" + h for h in text["hashtags"])
    if platform == "x":
        body = text["title"]
    else:
        body = "\n\n".join(x for x in (text["title"], text["caption"]) if x)
    return "\n\n".join(x for x in (body, tags) if x)


# ---------------------------------------------------------- counting
# X (docs.x.com/fundamentals/counting-characters, twitter-text config v3):
# text is NFC-normalized; code points in the ranges below weigh 1 (this
# includes Latin, Devanagari and the other Indic scripts), every other code
# point 2 (CJK, emoji...); an emoji counts 2 however many code points it has
# (skin tones, ZWJ sequences, families); a link counts 23. The docs do not
# cover flags, keycaps or links without "https://"; they are counted so the
# total is never lower than X's: a flag or keycap as one emoji (2), a bare
# domain as the larger of 23 and its own length.
X_LIGHT = ((0, 4351), (8192, 8205), (8208, 8223), (8242, 8247))
X_LINK = 23
_SCHEME_URL = re.compile(r"(?ia)\b(?:https?://|www\.)[^\s]+")
_BARE_URL = re.compile(
    r"(?ia)(?<![\w@./-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:com|net|org|info|io|co|in|gg|tv|me|ly|be|us|uk|app|dev|xyz|ai|ca|de|fr|jp)"
    r"(?![\w-])(?:/[^\s]*)?")
_SEQUENCE = {0xFE0E, 0xFE0F, 0x20E3}            # variation selectors, keycap


def _pictographic(cp):
    return (0x1F000 <= cp <= 0x1FAFF or 0x2600 <= cp <= 0x27BF or 0x2300 <= cp <= 0x23FF
            or 0x2B00 <= cp <= 0x2BFF)


def _modifier(cp):
    return cp in _SEQUENCE or 0x1F3FB <= cp <= 0x1F3FF or 0xE0020 <= cp <= 0xE007F


def _emoji_at(cps, i):
    """Number of code points of the emoji starting at ``cps[i]`` (0: none)."""
    n, cp = len(cps), cps[i]
    if 0x1F1E6 <= cp <= 0x1F1FF:                       # regional indicators
        return 2 if i + 1 < n and 0x1F1E6 <= cps[i + 1] <= 0x1F1FF else 1
    if not (_pictographic(cp) or (i + 1 < n and cps[i + 1] in _SEQUENCE)):
        return 0
    j = i + 1
    while j < n and _modifier(cps[j]):
        j += 1
    while j + 1 < n and cps[j] == 0x200D and _pictographic(cps[j + 1]):   # ZWJ
        j += 2
        while j < n and _modifier(cps[j]):
            j += 1
    return j - i


def _x_weighted(text):
    cps = [ord(c) for c in text]
    total, i = 0, 0
    while i < len(cps):
        size = _emoji_at(cps, i)
        if size:
            total += 2
            i += size
            continue
        total += 1 if any(a <= cps[i] <= b for a, b in X_LIGHT) else 2
        i += 1
    return total


def x_length(text):
    """Weighted length of a post as X counts it (see above)."""
    text = unicodedata.normalize("NFC", str(text or ""))
    total, pos = 0, 0
    spans = sorted([(m.start(), m.end(), True) for m in _SCHEME_URL.finditer(text)]
                   + [(m.start(), m.end(), False) for m in _BARE_URL.finditer(text)])
    for start, end, scheme in spans:
        if start < pos:
            continue                                   # inside a link already counted
        total += _x_weighted(text[pos:start])
        link = text[start:end]
        total += X_LINK if scheme else max(X_LINK, _x_weighted(link))
        pos = end
    return total + _x_weighted(text[pos:])


def utf16_length(text):
    """UTF-16 code units: TikTok's documented unit. Also used for Instagram,
    whose documentation does not define a unit: it is never lower than the
    number of characters, so the check is conservative (an emoji counts 2)."""
    return len(str(text or "").encode("utf-16-le")) // 2


# a hashtag starts after a space, punctuation or the start - not inside a
# word (letters, combining marks, digits, "_") and not after "#" or "&"
_HASHTAG = re.compile(r"(?<![\w#&̀-ͯऀ-෿])#(?=[^\s#])[^\s#,.!?;:()\[\]{}<>\"']+")
_MENTION = re.compile(r"(?<![\w@])@[A-Za-z0-9_.]+")


def hashtags_in(text):
    return _HASHTAG.findall(str(text or ""))


def mentions_in(text):
    return _MENTION.findall(str(text or ""))


def clean_hashtag(tag):
    """Letters, combining marks (Indic vowel signs), digits and underscore."""
    return "".join(ch for ch in str(tag).lstrip("#")
                   if ch == "_" or unicodedata.category(ch)[0] in "LMN")


def checks(platform, text, clip_info):
    """Warnings for one platform; only that platform's own documented rules."""
    spec = PLATFORMS[platform]
    body = post_text(platform, text)
    warnings = []
    if "caption_max" in spec:
        length = utf16_length(body)
        if length > spec["caption_max"]:
            warnings.append(f"Caption is {length} characters; {spec['name']} allows "
                            f"{spec['caption_max']}.")
    if "hashtags_max" in spec and len(hashtags_in(body)) > spec["hashtags_max"]:
        warnings.append(f"More than {spec['hashtags_max']} hashtags; {spec['name']} "
                        "allows at most that many.")
    if "mentions_max" in spec and len(mentions_in(body)) > spec["mentions_max"]:
        warnings.append(f"More than {spec['mentions_max']} @mentions; {spec['name']} "
                        "allows at most that many.")
    if "text_max" in spec and x_length(body) > spec["text_max"]:
        warnings.append(f"Post text counts {x_length(body)} of {spec['text_max']} "
                        "characters on X (the limit for standard accounts; longer posts "
                        "need X Premium). Shorten the title or hashtags.")
    seconds = clip_info.get("duration")
    if spec.get("video_max_seconds") and seconds and seconds > spec["video_max_seconds"]:
        warnings.append(f"Video is {seconds:.0f} s; X allows "
                        f"{spec['video_max_seconds']} s without X Premium.")
    size = clip_info.get("bytes")
    if spec.get("video_max_bytes") and size and size > spec["video_max_bytes"]:
        warnings.append(f"Video is {size / 2**20:.0f} MB; X allows "
                        f"{spec['video_max_bytes'] // 2**20} MB without X Premium.")
    return warnings


# ---------------------------------------------------------------- packages

def _clip_details(clip):
    meta = _clip_meta(clip)
    duration = meta.get("duration")
    if duration is None and meta.get("end") is not None and meta.get("start") is not None:
        duration = float(meta["end"]) - float(meta["start"])
    render = meta.get("render") or {}
    verified = render.get("verified") or {}
    width, height = verified.get("width"), verified.get("height")
    aspect = None
    if width and height:
        aspect = {(9, 16): "9:16", (16, 9): "16:9", (1, 1): "1:1"}.get(
            min(((9, 16), (16, 9), (1, 1)),
                key=lambda r: abs(r[0] / r[1] - width / height)))
    return {"duration": float(verified.get("duration") or duration or 0) or None,
            "bytes": clip.stat().st_size, "aspect": aspect,
            "width": width, "height": height}


def package(path, clip, platform, text):
    """Write one platform's package folder; returns its record."""
    spec = PLATFORMS[platform]
    details = _clip_details(clip)
    target = folder(path) / clip.stem / platform
    target.mkdir(parents=True, exist_ok=True)
    body = post_text(platform, text)
    files = {"caption": target / ("post.txt" if platform == "x" else "caption.txt"),
             "metadata": target / "post.json", "instructions": target / "README.txt"}
    files["caption"].write_text(body + "\n", encoding="utf-8")
    poster = clip.with_suffix(".png")
    if poster.is_file():
        files["cover"] = target / "cover.png"
        shutil.copyfile(poster, files["cover"])
    warnings = checks(platform, text, details)
    metadata = {"platform": platform, "platform_name": spec["name"],
                "publishing": "manual", "published": False,
                "video": str(clip), "video_bytes": details["bytes"],
                "duration_seconds": details["duration"], "aspect": details["aspect"],
                "width": details["width"], "height": details["height"],
                "title": text["title"], "caption": body,
                "hashtags": ["#" + h for h in text["hashtags"]],
                "cover": str(files["cover"]) if "cover" in files else None,
                "warnings": warnings, "rules": spec["rules"], "rules_source": spec["source"],
                "created": time.time()}
    projects.atomic_json(files["metadata"], metadata)
    steps = [f"1. Open {spec['upload_url']} (or the {spec['name']} app).",
             f"2. Upload this video file (the rendered clip, not copied):\n   {clip}",
             f"3. Paste the text from {files['caption'].name}."]
    if "cover" in files:
        steps.append("4. Use cover.png as the cover/thumbnail if you want it.")
    if spec.get("how_to"):
        steps.append(f"\nHow to post it on {spec['name']}:\n" +
                     "\n".join(f"- {line}" for line in spec["how_to"]))
    files["instructions"].write_text(
        f"{spec['name']} - ready to upload\n\nThis is a manual export: Chopify has not "
        "posted it. The package has everything to post it yourself.\n\n" + "\n".join(steps) +
        ("\n\nCheck before posting:\n- " + "\n- ".join(warnings) if warnings else "") +
        "\n", encoding="utf-8")
    return {"status": "needs_attention" if warnings else "ready", "mode": "manual",
            "folder": str(target), "files": {k: v.name for k, v in files.items()},
            "warnings": warnings, "prepared_at": time.time(), "error": None,
            "text": text}


def prepare(root, project_id, clip_name, platforms, text=None, uploads=None,
            publish_draft=None, info=None):
    """Prepare one clip for each chosen platform, independently: one failure
    never undoes the others. YouTube: the existing upload draft (no upload)."""
    if not isinstance(platforms, list) or not platforms:
        raise ShareError("Choose at least one destination.")
    unknown = [p for p in platforms if p not in PLATFORMS]
    if unknown:
        raise ShareError(f"Unknown destination: {', '.join(map(str, unknown))}.")
    path, clip = clip_file(root, project_id, clip_name)
    base = default_text(path, clip, uploads, info)
    text = clean_text(text, base)
    results = {}
    for platform in dict.fromkeys(platforms):          # each once, in order
        try:
            if platform == "youtube":
                if publish_draft is None or uploads is None:
                    raise ShareError("YouTube is not available in this Studio.")
                entry = publish_draft(project_id, clip.name)
                if text.get("source") == "edited" and entry.get("state") == "draft":
                    meta = dict(entry.get("metadata") or {})
                    meta.update(title=text["title"], description=text["caption"],
                                hashtags=text["hashtags"])
                    entry = uploads.update_metadata(entry["id"], meta)
                results[platform] = youtube_status(entry)
            else:
                record = package(path, clip, platform, text)
                with _lock:
                    clips = _records(path)
                    clips.setdefault(clip.name, {})[platform] = record
                    _save(path, clips)
                results[platform] = public(record)
        except Exception as exc:            # noqa: BLE001 - reported per destination
            failed = {"status": "failed", "mode": PLATFORMS[platform]["mode"],
                      "error": str(exc) or exc.__class__.__name__,
                      "prepared_at": time.time()}
            if platform != "youtube":
                with _lock:
                    clips = _records(path)
                    previous = clips.get(clip.name, {}).get(platform)
                    # a failed refresh never hides a package that is still there
                    if not previous or not Path(previous.get("folder", "")).is_dir():
                        clips.setdefault(clip.name, {})[platform] = failed
                        _save(path, clips)
            results[platform] = public(failed)
    return {"clip": clip.name, "text": text, "results": results}


# ----------------------------------------------------------------- status

def public(record):
    status = record.get("status", "not_prepared")
    return {**{k: v for k, v in record.items() if k != "text"},
            "status": status, "label": LABELS[status]}


def youtube_status(entry):
    if not entry or entry.get("state") == "cancelled":
        return public({"status": "not_prepared", "mode": "api"})
    status, label = youtube_upload.stage(entry)
    shown = {k: entry.get(k) for k in ("progress", "bytes_sent", "size", "last_progress_at",
                                       "attempts", "next_attempt", "error", "url")}
    return {**public({"status": status, "mode": "api", "upload_id": entry["id"],
                      "upload_state": entry["state"], **shown,
                      "privacy": (entry.get("metadata") or {}).get("privacy"),
                      "visibility": entry.get("privacy_status"),
                      "can_retry": entry["state"] in ("failed", "quota_wait", "needs_attention")
                      or bool(entry["state"] == "queued" and entry.get("next_attempt"))}),
            "label": label}


def clip_status(path, clip, uploads=None, records=None):
    records = _records(path) if records is None else records
    out = {"youtube": youtube_status(_upload_for(uploads, clip))}
    for platform in MANUAL:
        record = records.get(clip.name, {}).get(platform)
        if record and record.get("status") != "failed" and not (
                Path(record.get("folder", "")).is_dir()
                and (Path(record["folder"]) / record["files"]["caption"]).is_file()):
            record = {"status": "not_prepared", "mode": "manual",
                      "note": "The package was removed (storage cleanup); prepare it again."}
        out[platform] = public(record or {"status": "not_prepared", "mode": "manual"})
    return out


def project_overview(root, project_id, uploads=None):
    path = projects.project_path(root, project_id)
    records = _records(path)
    clips = []
    for clip in sorted((path / "clips").glob("*.mp4")) if (path / "clips").is_dir() else []:
        if clip.name.startswith("_"):
            continue
        details = _clip_details(clip)
        clips.append({"name": clip.name,
                      "url": f"/media/{project_id}/clips/{clip.name}",
                      "poster": (f"/media/{project_id}/clips/{clip.stem}.png"
                                 if clip.with_suffix(".png").is_file() else None),
                      "duration": details["duration"], "bytes": details["bytes"],
                      "title": re.sub(r"(?i)\s*#shorts\b", "",
                                      str(_clip_meta(clip).get("title") or clip.stem)).strip(),
                      "destinations": clip_status(path, clip, uploads, records)})
    return clips


def package_file(root, project_id, clip_stem, platform, name):
    """A file inside one package (for download), validated."""
    path = projects.project_path(root, project_id)
    if platform not in MANUAL:
        raise ShareError("Unknown package.")
    base = (folder(path) / str(clip_stem) / platform).resolve()
    file = (base / str(name)).resolve()
    if file.parent != base or file.name not in {"caption.txt", "post.txt", "post.json",
                                                 "README.txt", "cover.png"}:
        raise ShareError("Unknown package file.")
    return file


def package_folder(root, project_id, clip_name, platform):
    path, clip = clip_file(root, project_id, clip_name)
    record = _records(path).get(clip.name, {}).get(platform)
    if platform not in MANUAL or not record or not Path(record.get("folder", "")).is_dir():
        raise ShareError("Prepare this package first.")
    return Path(record["folder"])


def history(root, uploads=None, limit=200):
    """Upload history (the existing YouTube queue) and prepared packages,
    newest first. Packages are never shown as posts."""
    items = []
    titles = {}
    for entry in (uploads.entries() if uploads else []):
        status = youtube_status(entry)
        items.append({**status, "platform": "youtube", "project_id": entry.get("project_id"),
                      "clip": entry.get("name"),
                      "title": (entry.get("metadata") or {}).get("title"),
                      "at": entry.get("uploaded_at") or entry.get("updated")
                      or entry.get("created")})
    for file in Path(root).glob(f"*/share/{RECORDS}"):
        project_id = file.parent.parent.name
        for clip, by_platform in _records(file.parent.parent).items():
            for platform, record in by_platform.items():
                if platform not in MANUAL:
                    continue
                items.append({"platform": platform, "project_id": project_id, "clip": clip,
                              "status": record.get("status", "not_prepared"),
                              "label": LABELS.get(record.get("status"), "Not prepared"),
                              "url": None, "error": record.get("error"),
                              "warnings": record.get("warnings") or [],
                              "title": (record.get("text") or {}).get("title"),
                              "at": record.get("prepared_at")})
    for item in items:
        pid = item.get("project_id")
        if pid and pid not in titles:
            try:
                import project_admin
                titles[pid] = project_admin.display_title(
                    projects.read_project(projects.project_path(root, pid)))
            except (OSError, ValueError, KeyError):
                titles[pid] = pid
        item["project_title"] = titles.get(pid)
    items.sort(key=lambda i: -(i.get("at") or 0))
    return items[:limit]


def spec():
    return {"platforms": PLATFORMS, "labels": LABELS, "statuses": STATUSES}
