"""Campaign profiles and their assets (Phase 10: workspace only).

A campaign profile describes one clipping campaign: its name, URL, target
platforms, the original brief (kept exactly as pasted), permitted sources,
a logo, reference files, required mentions/hashtags, a caption template and
notes. Later phases will add structured requirements (AI parsing), logo
rendering and campaign-specific clip selection; the schema reserves room for
them (``structured``) without using it yet.

Storage - in Chopify's user configuration folder, never in the repository:

    <config>/campaigns/<campaign id>/campaign.json
    <config>/campaigns/<campaign id>/assets/<asset id><.ext>

* Every campaign has a stable id (``cmp_`` + 12 hex characters) and its own
  folder, so profiles cannot overwrite one another.
* ``campaign.json`` is written atomically. Saves carry the ``revision`` they
  were based on; a save based on an older revision is refused instead of
  silently overwriting newer changes.
* Uploaded files are copies streamed into the campaign's ``assets`` folder;
  Chopify never touches the user's original file. File types are checked by
  extension and content signature, sizes are limited per kind.
* Deleting a campaign removes only its own folder inside the campaigns root
  (never through a link) and needs an explicit confirmation.
"""
import hashlib
import json
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

SCHEMA_VERSION = 1
PLATFORMS = ("youtube", "tiktok", "instagram", "x")
ID_RE = re.compile(r"^cmp_[0-9a-f]{12}$")
ASSET_RE = re.compile(r"^ast_[0-9a-f]{12}$")
MB = 1024 * 1024

# extension -> (kind, mime, max size)
TYPES = {
    ".png": ("image", "image/png", 25 * MB), ".jpg": ("image", "image/jpeg", 25 * MB),
    ".jpeg": ("image", "image/jpeg", 25 * MB), ".webp": ("image", "image/webp", 25 * MB),
    ".gif": ("image", "image/gif", 25 * MB), ".bmp": ("image", "image/bmp", 25 * MB),
    ".mp4": ("video", "video/mp4", 1024 * MB), ".mov": ("video", "video/quicktime", 1024 * MB),
    ".webm": ("video", "video/webm", 1024 * MB), ".mkv": ("video", "video/x-matroska", 1024 * MB),
    ".m4v": ("video", "video/mp4", 1024 * MB),
    ".pdf": ("pdf", "application/pdf", 100 * MB),
    ".txt": ("document", "text/plain", 20 * MB), ".md": ("document", "text/markdown", 20 * MB),
    ".csv": ("document", "text/csv", 20 * MB), ".json": ("document", "application/json", 20 * MB),
    ".docx": ("document", "application/vnd.openxmlformats-officedocument."
              "wordprocessingml.document", 100 * MB),
    ".pptx": ("document", "application/vnd.openxmlformats-officedocument."
              "presentationml.presentation", 200 * MB),
    ".xlsx": ("document", "application/vnd.openxmlformats-officedocument."
              "spreadsheetml.sheet", 100 * MB),
    ".zip": ("archive", "application/zip", 500 * MB),
    ".mp3": ("audio", "audio/mpeg", 200 * MB), ".wav": ("audio", "audio/wav", 500 * MB),
    ".m4a": ("audio", "audio/mp4", 200 * MB),
}
LOGO_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
LOGO_MAX = 10 * MB
# Content signatures (first bytes); types without a fixed signature are text.
SIGNATURES = {
    ".png": [b"\x89PNG\r\n\x1a\n"], ".jpg": [b"\xff\xd8\xff"], ".jpeg": [b"\xff\xd8\xff"],
    ".gif": [b"GIF87a", b"GIF89a"], ".bmp": [b"BM"], ".pdf": [b"%PDF-"],
    ".webp": [b"RIFF"], ".wav": [b"RIFF"], ".zip": [b"PK\x03\x04", b"PK\x05\x06"],
    ".docx": [b"PK\x03\x04"], ".pptx": [b"PK\x03\x04"], ".xlsx": [b"PK\x03\x04"],
    ".mkv": [b"\x1a\x45\xdf\xa3"], ".webm": [b"\x1a\x45\xdf\xa3"],
    ".mp3": [b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"],
}
TEXT_TYPES = {".txt", ".md", ".csv", ".json"}
LIMITS = {"name": 120, "url": 2000, "brief": 200_000, "notes": 50_000,
          "caption_template": 5_000, "list_items": 200, "item": 500}

_lock = threading.RLock()


class CampaignError(ValueError):
    pass


class Conflict(CampaignError):
    """The campaign changed since it was loaded."""


# ------------------------------------------------------------------ paths

def root():
    import youtube_auth
    path = Path(youtube_auth.config_dir()) / "campaigns"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _folder(campaign_id):
    if not isinstance(campaign_id, str) or not ID_RE.match(campaign_id):
        raise CampaignError("Unknown campaign.")
    from project_admin import is_reparse
    base = root().resolve()
    folder = base / campaign_id
    if folder.exists() or is_reparse(folder):
        if is_reparse(folder):
            raise CampaignError("This campaign folder is a link; Chopify will not use it.")
        if folder.resolve().parent != base:
            raise CampaignError("This campaign folder is outside Chopify's storage.")
    return folder


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    temp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    for attempt in range(10):
        try:
            os.replace(temp, path)
            return
        except PermissionError:          # Windows: a reader has it open
            time.sleep(0.05 * (attempt + 1))
    os.replace(temp, path)


# ------------------------------------------------------------- validation

def _text(value, field, limit):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise CampaignError(f"{field} must be text.")
    if len(value) > limit:
        raise CampaignError(f"{field} is too long (at most {limit:,} characters).")
    return value


def _url(value, field):
    value = _text(value, field, LIMITS["url"]).strip()
    if value:
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise CampaignError(f"{field} must be an http(s) address.")
    return value


def _lines(value, field):
    """A list of non-empty strings (accepts a list or newline/comma text)."""
    if value is None:
        return []
    if isinstance(value, str):
        value = re.split(r"[\r\n]+", value)
    if not isinstance(value, list):
        raise CampaignError(f"{field} must be a list.")
    out = []
    for item in value:
        if not isinstance(item, str):
            raise CampaignError(f"{field} must contain text.")
        item = item.strip()
        if item:
            if len(item) > LIMITS["item"]:
                raise CampaignError(f"An entry in {field} is too long.")
            out.append(item)
    if len(out) > LIMITS["list_items"]:
        raise CampaignError(f"{field} has too many entries (at most {LIMITS['list_items']}).")
    return out


def _tags(value, field, prefix):
    """Mentions/hashtags: split on spaces, commas or lines; keep the user's spelling."""
    if isinstance(value, str):
        value = re.split(r"[\s,]+", value)
    items = _lines(value, field)
    for item in items:
        if not re.fullmatch(rf"\{prefix}?[\w.\-]+", item):
            raise CampaignError(f"{field}: '{item}' is not a valid {prefix}tag.")
    return items


def clean(fields):
    """Validated editable fields (the brief is kept byte-for-byte)."""
    if not isinstance(fields, dict):
        raise CampaignError("Campaign details are missing.")
    name = _text(fields.get("name"), "Campaign name", LIMITS["name"]).strip()
    if not name:
        raise CampaignError("Give the campaign a name.")
    platforms = fields.get("platforms") or []
    if not isinstance(platforms, list) or any(p not in PLATFORMS for p in platforms):
        raise CampaignError(f"Platforms must be chosen from: {', '.join(PLATFORMS)}.")
    sources = fields.get("sources") or {}
    if not isinstance(sources, dict):
        raise CampaignError("Sources must be an object with urls and channels.")
    urls = _lines(sources.get("urls"), "Permitted source URLs")
    for item in urls:
        _url(item, "Permitted source URL")
    requirements = fields.get("requirements") or {}
    if not isinstance(requirements, dict):
        raise CampaignError("Requirements must be an object.")
    return {
        "name": name,
        "url": _url(fields.get("url"), "Campaign URL"),
        "platforms": [p for p in PLATFORMS if p in platforms],
        "brief": _text(fields.get("brief"), "Campaign brief", LIMITS["brief"]),
        "sources": {"urls": urls,
                    "channels": _lines(sources.get("channels"), "Permitted channels")},
        "requirements": {
            "mentions": _tags(requirements.get("mentions"), "Required mentions", "@"),
            "hashtags": _tags(requirements.get("hashtags"), "Hashtags", "#"),
            "caption_template": _text(requirements.get("caption_template"),
                                      "Caption template", LIMITS["caption_template"])},
        "notes": _text(fields.get("notes"), "Notes", LIMITS["notes"]),
    }


# ----------------------------------------------------------------- store

def _new_id(prefix):
    return f"{prefix}_{secrets.token_hex(6)}"


def load(campaign_id):
    path = _folder(campaign_id) / "campaign.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CampaignError("Campaign not found.") from exc
    except (OSError, ValueError) as exc:
        raise CampaignError(f"Campaign file could not be read: {exc}") from exc
    if not isinstance(data, dict) or data.get("id") != campaign_id:
        raise CampaignError("Campaign file is damaged.")
    return data


def list_campaigns():
    """Summaries, newest first; damaged folders are reported, never deleted."""
    out = []
    for folder in sorted(root().iterdir()):
        if not ID_RE.match(folder.name):
            continue
        try:
            data = load(folder.name)
        except CampaignError as exc:
            out.append({"id": folder.name, "name": None, "error": str(exc)})
            continue
        out.append({"id": data["id"], "name": data["name"], "platforms": data["platforms"],
                    "updated": data["updated"], "created": data["created"],
                    "assets": len(data["assets"]), "logo": data.get("logo")})
    return sorted(out, key=lambda c: -(c.get("updated") or 0))


def create(fields):
    fields = clean(fields)
    now = time.time()
    with _lock:
        campaign_id = _new_id("cmp")
        while _folder(campaign_id).exists():
            campaign_id = _new_id("cmp")
        data = {"schema": SCHEMA_VERSION, "id": campaign_id, **fields, "logo": None,
                "assets": [], "structured": None, "created": now, "updated": now,
                "revision": 1}
        _write_json(_folder(campaign_id) / "campaign.json", data)
    return data


def update(campaign_id, fields, revision):
    """Save edited fields; ``revision`` must be the one the edit started from."""
    fields = clean(fields)
    with _lock:
        data = load(campaign_id)
        if revision is not None and int(revision) != int(data["revision"]):
            raise Conflict("This campaign was changed elsewhere since you opened it. "
                           "Reload it and apply your changes again.")
        data.update(fields, updated=time.time(), revision=int(data["revision"]) + 1)
        _write_json(_folder(campaign_id) / "campaign.json", data)
    return data


def duplicate(campaign_id):
    """A new, independent campaign with copies of every asset."""
    with _lock:
        source = load(campaign_id)
        copy = create({**source, "name": f"{source['name']} (copy)"[:LIMITS["name"]]})
        folder = _folder(copy["id"])
        mapping = {}
        for asset in source["assets"]:
            new_id = _new_id("ast")
            src = _folder(campaign_id) / "assets" / asset["file"]
            dst = folder / "assets" / f"{new_id}{Path(asset['file']).suffix}"
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copy["assets"].append({**asset, "id": new_id, "file": dst.name,
                                   "added": time.time()})
            mapping[asset["id"]] = new_id
        copy["logo"] = mapping.get(source.get("logo"))
        copy["revision"] = 2
        copy["updated"] = time.time()
        _write_json(folder / "campaign.json", copy)
        import campaign_requirements          # Phase 11: drafts, approvals and versions too
        campaign_requirements.copy_to(campaign_id, copy["id"], mapping)
        copy = load(copy["id"])
    return copy


def remove(campaign_id, confirm=False):
    if confirm is not True:
        raise CampaignError("Removing a campaign needs your confirmation.")
    from project_admin import _walk
    with _lock:
        folder = _folder(campaign_id)
        if not folder.is_dir():
            raise CampaignError("Campaign not found.")
        folder = folder.resolve()
        files, links, dirs = _walk(folder)
        for link in links:                   # the link itself only, never its target
            try:
                os.rmdir(link)
            except OSError:
                os.unlink(link)
        for file in files:
            if folder not in file.resolve().parents:
                raise CampaignError("Refusing to delete a file outside campaign storage.")
            os.unlink(file)
        for directory in sorted(dirs, key=lambda d: len(d.parts), reverse=True):
            directory.rmdir()
        folder.rmdir()
    return {"removed": campaign_id}


# ---------------------------------------------------------------- assets

def safe_name(name):
    name = Path(str(name or "file")).name
    name = re.sub(r"[^\w.\- ()]+", "_", name).strip(" .")
    return (name or "file")[:120]


def check_type(name, head, role):
    """(extension, kind, mime, max_size) or CampaignError."""
    ext = Path(name).suffix.lower()
    if ext not in TYPES:
        raise CampaignError(f"Files of type '{ext or 'unknown'}' are not accepted. Allowed: "
                            + ", ".join(sorted(TYPES)))
    if role == "logo" and ext not in LOGO_TYPES:
        raise CampaignError("A logo must be an image (PNG with transparency recommended).")
    kind, mime, limit = TYPES[ext]
    if role == "logo":
        limit = min(limit, LOGO_MAX)
    signatures = SIGNATURES.get(ext)
    if signatures and not any(head.startswith(s) for s in signatures):
        raise CampaignError(f"'{name}' does not look like a real {ext} file.")
    if ext == ".webp" and head[8:12] != b"WEBP":
        raise CampaignError(f"'{name}' does not look like a real .webp file.")
    if ext in (".mp4", ".mov", ".m4v", ".m4a") and head[4:8] != b"ftyp":
        raise CampaignError(f"'{name}' does not look like a real {ext} file.")
    if ext in TEXT_TYPES and b"\x00" in head[:4096]:
        raise CampaignError(f"'{name}' is not a text file.")
    return ext, kind, mime, limit


def png_info(path):
    """(width, height, has_transparency) for a PNG, else None."""
    with open(path, "rb") as f:
        data = f.read(64 * 1024)
    if not data.startswith(b"\x89PNG\r\n\x1a\n") or data[12:16] != b"IHDR":
        return None
    width, height = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    color_type = data[25]
    return width, height, color_type in (4, 6) or b"tRNS" in data


def add_asset(campaign_id, filename, stream, length, role="reference", chunk=1024 * 1024):
    """Store an uploaded file (a copy) and record it. ``stream`` has ``read``."""
    if role not in ("logo", "reference"):
        raise CampaignError("Asset role must be logo or reference.")
    load(campaign_id)                              # exists and is readable
    name = safe_name(filename)
    if length <= 0:
        raise CampaignError(f"'{name}' is empty.")
    head = stream.read(min(length, 8192))
    ext, kind, mime, limit = check_type(name, head, role)
    if length > limit:
        raise CampaignError(f"'{name}' is {length / MB:.1f} MB; the limit for this kind of "
                            f"file is {limit / MB:.0f} MB.")
    asset_id = _new_id("ast")
    folder = _folder(campaign_id) / "assets"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{asset_id}{ext}"
    partial = folder / f".{asset_id}.part"
    digest = hashlib.sha256(head)
    written = len(head)
    try:
        with open(partial, "wb") as out:
            out.write(head)
            while written < length:
                block = stream.read(min(chunk, length - written))
                if not block:
                    raise CampaignError("The upload stopped before the whole file arrived.")
                out.write(block)
                digest.update(block)
                written += len(block)
        os.replace(partial, target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    record = {"id": asset_id, "name": name, "file": target.name, "kind": kind, "mime": mime,
              "size": written, "sha256": digest.hexdigest(), "role": role, "added": time.time()}
    if ext == ".png":
        info = png_info(target)
        if info:
            record.update(width=info[0], height=info[1], transparent=bool(info[2]))
    with _lock:
        data = load(campaign_id)
        replaced = None
        if role == "logo":
            replaced = data.get("logo")
        data["assets"].append(record)
        if role == "logo":
            data["logo"] = asset_id
            # the previous logo stays as a reference file (never silently deleted)
            for asset in data["assets"]:
                if asset["id"] == replaced:
                    asset["role"] = "reference"
        data.update(updated=time.time(), revision=int(data["revision"]) + 1)
        _write_json(_folder(campaign_id) / "campaign.json", data)
    return data, record


def asset_path(campaign_id, asset_id):
    if not isinstance(asset_id, str) or not ASSET_RE.match(asset_id):
        raise CampaignError("Unknown asset.")
    data = load(campaign_id)
    record = next((a for a in data["assets"] if a["id"] == asset_id), None)
    if record is None:
        raise CampaignError("Unknown asset.")
    path = _folder(campaign_id) / "assets" / record["file"]
    if not path.is_file():
        raise CampaignError("The stored file is missing.")
    return path, record


def remove_asset(campaign_id, asset_id, confirm=False):
    if confirm is not True:
        raise CampaignError("Removing a file needs your confirmation.")
    with _lock:
        path, record = asset_path(campaign_id, asset_id)
        data = load(campaign_id)
        data["assets"] = [a for a in data["assets"] if a["id"] != asset_id]
        if data.get("logo") == asset_id:
            data["logo"] = None
        data.update(updated=time.time(), revision=int(data["revision"]) + 1)
        _write_json(_folder(campaign_id) / "campaign.json", data)
        path.unlink(missing_ok=True)            # Chopify's own copy only
    return data
