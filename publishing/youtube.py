"""YouTube through Chopify's existing upload queue (``youtube_upload``).

No second upload path: a publishing job creates (or reuses) the clip's upload
entry, approves it with the user's confirmation, and the existing worker does
the resumable upload, retries, quota and daily-limit checks. This adapter
only reads the entry back: "Published" needs YouTube's confirmed video ID.
"""
import publish_meta
import youtube_upload
from publishing import status as S
from publishing.base import Adapter, NotConnected, PublishError, Transient, UnknownOutcome

PLATFORM = "youtube"


class YouTube(Adapter):
    platform = PLATFORM
    name = "YouTube"
    mode = "queue"

    def __init__(self, account, uploads, kick=None):
        self.account, self.uploads, self.kick = account, uploads, kick or (lambda: None)

    def connection(self):
        info = self.account.status()
        state = (S.CONNECTED if info.get("connected") else
                 S.NOT_CONNECTED if info.get("client_configured") else S.NEEDS_CONFIGURATION)
        usage = self.uploads.usage()
        return {"platform": PLATFORM, "name": "YouTube", "mode": self.mode, "state": state,
                "label": S.CONNECTION_LABELS[state], "can_publish": state == S.CONNECTED,
                "account": ({"id": (info.get("channel") or {}).get("id"),
                             "name": (info.get("channel") or {}).get("title")}
                            if info.get("connected") else None),
                "reason": ("Uploads through the existing YouTube queue "
                           f"({usage.get('uploads_left_today', 0)} upload(s) left today)."
                           if state == S.CONNECTED else
                           "Connect your channel in Settings → YouTube account."),
                "requires": ["Google OAuth client (Desktop app)", "YouTube channel"],
                "default_privacy": self.uploads.settings().get("privacy", "private")}

    def preflight(self, clip, options):
        try:
            publish_meta.clean(options.get("metadata") or {}, self.uploads.settings())
        except ValueError as exc:
            return [str(exc)]
        return []

    def disconnect(self):
        return self.account.disconnect()

    def run(self, job, update, progress):
        try:
            return self._run(job, update, progress)
        except youtube_upload.StoreBusy as exc:
            raise Transient(str(exc)) from exc
        except youtube_upload.UploadError as exc:
            raise PublishError(str(exc)) from exc

    def _run(self, job, update, progress):
        if not self.account.status().get("connected"):
            raise NotConnected("Connect a YouTube channel first (Settings → YouTube account).")
        remote = job.setdefault("remote", {})
        entry = self.uploads.get(remote["upload_id"]) if remote.get("upload_id") else None
        if entry is None:
            meta = publish_meta.clean(job["options"]["metadata"], self.uploads.settings())
            entry = self.uploads.draft(job["project_id"], job["file"], meta,
                                       {"publish_job": job["id"]})
            if entry["state"] in youtube_upload.TAKEN and \
                    entry.get("publish_job") != job["id"]:
                where = f" ({entry['url']})" if entry.get("url") else ""
                raise PublishError("This exact video is already queued or uploaded on "
                                   f"YouTube{where}; it is not uploaded twice.")
            if entry["state"] == "draft":
                entry = self.uploads.update_metadata(entry["id"], meta)
            if entry["state"] in ("draft", "failed", "cancelled"):
                # the user confirmed Publish for YouTube in the review dialog
                entry = self.uploads.approve(entry["id"], meta, confirm=True)
            update(remote={**remote, "upload_id": entry["id"]})
            self.kick()
        # Read every few seconds while the upload queue still works on it; the
        # queue retries by itself, so waiting there never counts as a failure here.
        stage, label = youtube_upload.stage(entry)
        detail = ": ".join(filter(None, [label, entry.get("error")]))
        if stage == "published":
            return {"state": S.PUBLISHED, "post_id": entry["video_id"], "url": entry.get("url"),
                    "detail": f"On YouTube as {entry['privacy_status']}."}
        if stage == "processing":
            return {"state": S.PROCESSING, "check_after": 15, "detail": label}
        if stage == "needs_attention":
            raise UnknownOutcome(detail)
        if stage == "failed":
            raise PublishError(f"YouTube upload failed: {entry.get('error') or label}")
        if stage in ("cancelled", "ready"):
            return {"state": S.CANCELLED, "detail": "The YouTube upload was withdrawn."}
        state = {"rate_limited": S.RATE_LIMITED, "queued": S.QUEUED,
                 "retry_scheduled": S.QUEUED}.get(stage, S.UPLOADING)
        return {"state": state, "check_after": 5, "detail": detail}
