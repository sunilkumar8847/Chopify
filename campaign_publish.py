"""Campaign publishing and submission tracking (Phase 15).

Publishing reuses Chopify's existing integrations:

* **YouTube** - the existing OAuth account and approval-gated, resumable
  upload queue (youtube_upload.UploadQueue): persistent state, progress,
  retries, quota handling, duplicate protection by file hash and recovery
  after a restart all come from there. Chopify adds the campaign metadata and
  keeps the link between the clip and its upload.
* **TikTok, Instagram, X** - Chopify has no official API integration for
  them, so it prepares an **export package** (the video's path plus ready-to-
  copy title, caption and hashtags) and the user publishes manually and
  records the URL. These are always labelled "manual".

Submission tracking (``<campaign>/production/tracking.json``) records, per
clip: the prepared metadata, publications (platform, mode, upload id, URL,
timestamp), the campaign submission and the external review. Review results
(accepted, rejected, changes requested) are only ever entered by the user;
nothing is marked accepted automatically. Source videos and clips are never
deleted or changed.
"""
import copy
import json
import re
import time
from pathlib import Path
from urllib.parse import urlparse

import campaign_context
import campaign_render
import campaigns
import projects
import publish_meta
import youtube_upload

TRACKING_VERSION = 1
PLATFORMS = {"youtube": "YouTube", "tiktok": "TikTok", "instagram": "Instagram", "x": "X"}
API_PLATFORMS = ("youtube",)
URL_HOSTS = {"youtube": ("youtube.com", "youtu.be"), "tiktok": ("tiktok.com",),
             "instagram": ("instagram.com",), "x": ("x.com", "twitter.com")}
SUBMISSION = ("not_started", "pending", "submitted")
REVIEW = ("not_submitted", "pending", "accepted", "rejected", "changes_requested")
REVIEW_LABELS = {"not_submitted": "Not submitted", "pending": "External review pending",
                 "accepted": "Accepted", "rejected": "Rejected",
                 "changes_requested": "Changes requested"}


class PublishError(campaigns.CampaignError):
    pass


# --------------------------------------------------------------- storage

def _path(campaign_id):
    return campaigns._folder(campaign_id) / "production" / "tracking.json"


def entries(campaign_id):
    path = _path(campaign_id)
    data = campaign_context.cr._read(path) if path.exists() else None
    return (data or {}).get("entries") or {}


def _save(campaign_id, all_entries):
    campaigns._write_json(_path(campaign_id), {"version": TRACKING_VERSION,
                                               "entries": all_entries})


def _mutate(campaign_id, key, change):
    with campaigns._lock:
        all_entries = entries(campaign_id)
        if key not in all_entries:
            raise PublishError("Prepare this clip for publishing first.")
        record = all_entries[key]
        result = change(record)
        record["updated"] = time.time()
        _save(campaign_id, all_entries)
        return record if result is None else result


def _event(record, event, detail=""):
    record.setdefault("history", []).append({"at": time.time(), "event": event,
                                             "detail": str(detail)[:300]})


def _clip(root, project_id, clip_name):
    path = projects.project_path(root, project_id)
    clip = (path / "clips" / str(clip_name)).resolve()
    if clip.parent != (path / "clips").resolve() or clip.suffix != ".mp4" or not clip.is_file():
        raise PublishError("Choose a rendered campaign clip.")
    return path, clip


# -------------------------------------------------------------- metadata

def _fill(template, values):
    def sub(match):
        key = match.group(1).lower()
        return values.get(key, match.group(0))
    return re.sub(r"\{(\w+)\}", sub, template)


def metadata(campaign_id, clip_meta):
    """Publishing metadata from the campaign profile and requirements.

    Only what the campaign states is added: required mentions and hashtags
    (where the requirements put them in the description) and the profile's
    caption template. Nothing else is invented."""
    ctx = campaign_context.load(campaign_id)
    campaign = ctx["campaign"]
    info = campaign_render.load(campaign_id)
    settings = info["settings"]["text"]
    candidate = (clip_meta.get("campaign") or {}).get("candidate") or {}
    title = str(candidate.get("title") or clip_meta.get("title") or "Clip").replace("#shorts", "")
    title = re.sub(r"\s+", " ", title).strip()[:100]
    mentions = [v for v in campaign_render.required_text(ctx) if v.startswith("@")]
    hashtags = [v for v in campaign_render.required_text(ctx) if v.startswith("#")]
    for m in campaign["requirements"]["mentions"]:
        if m.lower() not in {x.lower() for x in mentions}:
            mentions.append(m if m.startswith("@") else "@" + m)
    for h in campaign["requirements"]["hashtags"]:
        if h.lower() not in {x.lower() for x in hashtags}:
            hashtags.append(h if h.startswith("#") else "#" + h)
    in_description_mentions = mentions if settings["mentions_in"] == "description" else []
    in_description_tags = hashtags if settings["hashtags_in"] == "description" else []
    template = campaign["requirements"]["caption_template"].strip()
    values = {"title": title, "campaign": campaign["name"],
              "mentions": " ".join(mentions), "hashtags": " ".join(hashtags),
              "url": campaign["url"] or ""}
    if template:
        description = _fill(template, values)
    else:
        description = "\n\n".join(x for x in (title, " ".join(in_description_mentions)) if x)
    for item in in_description_mentions + in_description_tags:
        if item.lower() not in description.lower():
            description = (description + "\n" + item).strip()
    notes = []
    for r in campaign_context.by_category(ctx, "publication.caption_format"):
        notes.append(f"Caption format requirement: \"{r['instruction']}\" - check the "
                     "description follows it.")
    privacy = None
    for r in campaign_context.by_category(ctx, "publication.privacy", "youtube"):
        value = str(r["value"]).lower()
        privacy = next((p for p in publish_meta.PRIVACY if p in value), None) or privacy
    if privacy:
        notes.append(f"The requirements ask for {privacy} visibility.")
    meta = {"title": title, "description": description[:4900],
            "hashtags": [h.lstrip("#") for h in in_description_tags],
            "tags": [], "privacy": privacy or publish_meta.DEFAULT_PRIVACY}
    if publish_meta.devanagari_fields(meta):
        meta = publish_meta.romanize_meta(meta)
    return meta, notes


def prepare(root, campaign_id, project_id, clip_name, regenerate=False):
    """Create (or return) the tracking record of a campaign clip, with metadata."""
    path, clip = _clip(root, project_id, clip_name)
    state = projects.read_project(path)
    if (state.get("campaign") or {}).get("id") != campaign_id:
        raise PublishError("This project is not linked to the campaign.")
    meta_file = clip.with_suffix(".meta.json")
    clip_meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else {}
    if (clip_meta.get("campaign") or {}).get("campaign_id") not in (None, campaign_id):
        raise PublishError("This clip was rendered for another campaign.")
    key = f"{project_id}/{clip.name}"
    with campaigns._lock:
        all_entries = entries(campaign_id)
        record = all_entries.get(key)
        if record and not regenerate:
            return record
        meta, notes = metadata(campaign_id, clip_meta)
        if record:
            if any(p.get("state") in ("queued", "uploading", "uploaded", "published",
                                      "needs_attention")
                   for p in record["publications"]):
                raise PublishError("This clip is already being published; its metadata is "
                                   "kept.")
            record.update(metadata=meta, metadata_notes=notes, metadata_source="campaign")
            _event(record, "metadata regenerated")
        else:
            from campaign_compliance import sha256
            record = {"key": key, "project_id": project_id, "clip": clip.name,
                      "file": str(clip), "sha256": sha256(clip), "created": time.time(),
                      "title": meta["title"], "metadata": meta, "metadata_notes": notes,
                      "metadata_source": "campaign", "platform": "youtube",
                      "publications": [],
                      "submission": {"status": "not_started", "submitted_at": None,
                                     "note": ""},
                      "review": {"status": "not_submitted", "note": "", "updated_at": None},
                      "history": []}
            _event(record, "selected for publishing")
        record["updated"] = time.time()
        all_entries[key] = record
        _save(campaign_id, all_entries)
        return record


def save_metadata(campaign_id, key, meta, platform=None):
    if platform is not None and platform not in PLATFORMS:
        raise PublishError("Unknown platform.")
    clean = publish_meta.clean(meta or {})

    def change(record):
        if any(p.get("state") in ("queued", "uploading", "uploaded", "needs_attention")
               and p["platform"] == "youtube" for p in record["publications"]):
            raise PublishError("This clip is queued or uploaded on YouTube; its metadata can "
                               "no longer change here.")
        record["metadata"] = clean
        record["metadata_source"] = "edited"
        if platform:
            record["platform"] = platform
        _event(record, "metadata edited")
    return _mutate(campaign_id, key, change)


# ------------------------------------------------------------ publishing

def publish_youtube(campaign_id, key, uploads, account_status, privacy=None, confirm=False,
                    metadata_override=None):
    """Queue the clip on the existing YouTube upload queue (explicit confirmation)."""
    if confirm is not True:
        raise PublishError("Publishing needs your explicit confirmation.")
    if not account_status.get("connected"):
        raise PublishError("Connect a YouTube channel first (YouTube settings in a project, "
                           "or Dashboard). No upload was started.")
    record = entries(campaign_id).get(key)
    if not record:
        raise PublishError("Prepare this clip for publishing first.")
    for p in record["publications"]:
        if p["platform"] == "youtube" and p.get("state") in ("queued", "uploading", "uploaded",
                                                             "needs_attention"):
            raise PublishError("This clip is already queued or uploaded on YouTube.")
    meta = dict(metadata_override or record["metadata"])
    if privacy is not None:
        if privacy not in publish_meta.PRIVACY:
            raise PublishError("Privacy must be private, unlisted or public.")
        meta["privacy"] = privacy
    entry = uploads.draft(record["project_id"], record["file"], meta,
                          {"campaign_id": campaign_id})
    if entry.get("state") in ("uploading", "uploaded", "queued", "needs_attention"):
        raise PublishError("This exact video file is already queued or uploaded on YouTube.")
    if entry.get("state") == "draft":
        entry = uploads.update_metadata(entry["id"], meta)
    entry = uploads.approve(entry["id"], meta, confirm=True)

    def change(r):
        r["publications"] = [p for p in r["publications"]
                             if not (p["platform"] == "youtube" and p.get("state")
                                     in ("failed", "cancelled"))]
        r["publications"].append({"platform": "youtube", "mode": "api",
                                  "upload_id": entry["id"], "state": "queued",
                                  "privacy": meta.get("privacy"), "queued_at": time.time(),
                                  "url": None, "published_at": None})
        r["platform"] = "youtube"
        _event(r, "YouTube upload queued", meta.get("privacy"))
    return _mutate(campaign_id, key, change)


def sync(campaign_id, uploads):
    """Copy upload state/URL/time from the upload queue into tracking."""
    by_id = {e["id"]: e for e in (uploads.entries() if uploads else [])}
    changed = False
    with campaigns._lock:
        all_entries = entries(campaign_id)
        for record in all_entries.values():
            for p in record["publications"]:
                entry = by_id.get(p.get("upload_id"))
                if p["mode"] != "api" or entry is None:
                    continue
                status, label = youtube_upload.stage(entry)
                new = {"state": entry["state"], "status": status, "label": label,
                       "progress": entry.get("progress"),
                       "url": entry.get("url"), "error": entry.get("error"),
                       "published_at": entry.get("uploaded_at"),
                       "video_id": entry.get("video_id"),
                       "next_attempt": entry.get("next_attempt")}
                if any(p.get(k) != v for k, v in new.items()):
                    if new["state"] != p.get("state"):
                        _event(record, f"YouTube upload {new['state']}",
                               new["url"] or new["error"] or "")
                    p.update(new)
                    changed = True
        if changed:
            _save(campaign_id, all_entries)
    return all_entries


def cancel(campaign_id, key, uploads):
    record = entries(campaign_id).get(key) or {}
    pub = next((p for p in record.get("publications", []) if p["platform"] == "youtube"
                and p.get("state") in ("queued", "quota_wait", "failed")), None)
    if not pub:
        raise PublishError("There is no waiting YouTube upload to cancel.")
    uploads.cancel(pub["upload_id"])
    return sync(campaign_id, uploads)[key]


def retry(campaign_id, key, uploads):
    record = entries(campaign_id).get(key) or {}
    pub = next((p for p in record.get("publications", []) if p["platform"] == "youtube"
                and p.get("state") in ("failed", "quota_wait", "needs_attention")), None)
    if not pub:
        raise PublishError("There is no failed YouTube upload to retry.")
    uploads.retry(pub["upload_id"])
    return sync(campaign_id, uploads)[key]


def export_package(root, campaign_id, key, platform):
    """Ready-to-copy package for a platform Chopify cannot upload to."""
    if platform not in PLATFORMS:
        raise PublishError("Unknown platform.")
    record = entries(campaign_id).get(key)
    if not record:
        raise PublishError("Prepare this clip for publishing first.")
    path = projects.project_path(root, record["project_id"])
    clip = Path(record["file"])
    if not clip.is_file():
        raise PublishError("The rendered clip is missing.")
    meta = record["metadata"]
    hashtags = [h for h in meta.get("hashtags") or []
                if platform == "youtube" or str(h).lower() != "shorts"]   # YouTube-only tag
    tags = " ".join("#" + h.lstrip("#") for h in hashtags)
    caption = meta["description"]
    if platform != "youtube":
        caption = re.sub(r"(?i)\s*#shorts\b", "", caption).strip()
    if tags and tags.lower() not in caption.lower():
        caption = (caption + "\n" + tags).strip()
    campaign = campaigns.load(campaign_id)
    folder = path / "campaign_exports" / clip.stem
    folder.mkdir(parents=True, exist_ok=True)
    package = {"platform": platform, "platform_name": PLATFORMS[platform],
               "video": str(clip), "title": meta["title"], "caption": caption,
               "hashtags": ["#" + h.lstrip("#") for h in hashtags],
               "campaign": campaign["name"], "campaign_url": campaign["url"],
               "created": time.time(),
               "instructions": f"Upload the video file to {PLATFORMS[platform]} yourself, "
                               "paste the caption, then record the post URL in Chopify."}
    campaigns._write_json(folder / f"{platform}.json", package)
    (folder / f"{platform}.txt").write_text(
        f"{PLATFORMS[platform]} post - {campaign['name']}\n\nVideo file:\n{clip}\n\n"
        f"Title:\n{meta['title']}\n\nCaption:\n{caption}\n", encoding="utf-8")

    def change(r):
        existing = next((p for p in r["publications"] if p["platform"] == platform
                         and p["mode"] == "manual"), None)
        if existing is None:
            r["publications"].append({"platform": platform, "mode": "manual",
                                      "state": "ready_for_manual_upload",
                                      "package": str(folder / f"{platform}.txt"),
                                      "url": None, "published_at": None})
        else:
            existing["package"] = str(folder / f"{platform}.txt")
        _event(r, f"{PLATFORMS[platform]} export package prepared")
    record = _mutate(campaign_id, key, change)
    return {"record": record, "package": package}


def record_url(campaign_id, key, platform, url, published_at=None):
    """The user records where the clip was published (manual platforms, or a
    YouTube URL published outside Chopify)."""
    if platform not in PLATFORMS:
        raise PublishError("Unknown platform.")
    parsed = urlparse(str(url or "").strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not any(
            host == h or host.endswith("." + h) for h in URL_HOSTS[platform]):
        raise PublishError(f"Enter the {PLATFORMS[platform]} post URL "
                           f"({', '.join(URL_HOSTS[platform])}).")
    when = time.time() if published_at in (None, "") else float(published_at)

    def change(r):
        api = next((p for p in r["publications"] if p["platform"] == platform
                    and p["mode"] == "api"), None)
        if api and api.get("state") == "uploaded":
            raise PublishError("Chopify uploaded this clip; its URL is recorded already.")
        pub = next((p for p in r["publications"] if p["platform"] == platform
                    and p["mode"] == "manual"), None)
        if pub is None:
            pub = {"platform": platform, "mode": "manual"}
            r["publications"].append(pub)
        pub.update(state="published", url=parsed.geturl(), published_at=when,
                   recorded_at=time.time())
        _event(r, f"{PLATFORMS[platform]} URL recorded (manual)", parsed.geturl())
    return _mutate(campaign_id, key, change)


def set_submission(campaign_id, key, status, note=""):
    if status not in SUBMISSION:
        raise PublishError("Unknown submission status.")

    def change(r):
        if status == "submitted" and not any(p.get("url") for p in r["publications"]):
            raise PublishError("Record a published URL before marking the submission done.")
        r["submission"] = {"status": status, "note": str(note or "")[:500],
                           "submitted_at": time.time() if status == "submitted" else None}
        if status == "submitted" and r["review"]["status"] == "not_submitted":
            r["review"] = {"status": "pending", "note": "", "updated_at": time.time()}
        _event(r, f"submission {status}", note)
    return _mutate(campaign_id, key, change)


def set_review(campaign_id, key, status, note=""):
    """External review result, entered by the user (never automatic)."""
    if status not in REVIEW:
        raise PublishError("Unknown review status.")

    def change(r):
        if status != "not_submitted" and r["submission"]["status"] != "submitted":
            raise PublishError("Mark the campaign submission as done first.")
        r["review"] = {"status": status, "note": str(note or "")[:500],
                       "updated_at": time.time(), "entered_by": "user"}
        _event(r, f"review: {REVIEW_LABELS[status]}", note)
    return _mutate(campaign_id, key, change)


# --------------------------------------------------------------- views

def stage(record, report=None, clip_exists=True):
    """Where the clip is in the campaign workflow (for the dashboard)."""
    pubs = record["publications"]
    published = [p for p in pubs if p.get("state") in ("uploaded", "published") and p.get("url")]
    return {
        "video_selected": True, "render_completed": clip_exists,
        "compliance_available": bool(report), "compliance_stale": bool(report and report.get("stale")),
        "compliance": report and report.get("overall_label"),
        "publication_pending": any(p.get("state") in ("queued", "uploading", "quota_wait",
                                                      "ready_for_manual_upload") for p in pubs),
        "publication_failed": any(p.get("state") in ("failed", "needs_attention") for p in pubs),
        "publication_successful": bool(published),
        "published": [{"platform": p["platform"], "mode": p["mode"], "url": p["url"],
                       "label": p.get("label"), "published_at": p.get("published_at")}
                      for p in published],
        "submission": record["submission"]["status"],
        "review": record["review"]["status"],
        "review_label": REVIEW_LABELS[record["review"]["status"]]}


def history(root, campaign_id, uploads=None):
    """Every clip prepared for this campaign, newest first (clip may be gone)."""
    import campaign_compliance
    all_entries = sync(campaign_id, uploads) if uploads is not None else entries(campaign_id)
    out = []
    for record in all_entries.values():
        clip = Path(record["file"])
        try:
            report = campaign_compliance.report(root, campaign_id, record["project_id"],
                                                record["clip"], {"metadata": record["metadata"]})
        except (ValueError, OSError):
            report = None
        out.append({**copy.deepcopy(record), "clip_exists": clip.is_file(),
                    "stage": stage(record, report, clip.is_file())})
    return sorted(out, key=lambda r: -(r.get("updated") or 0))
