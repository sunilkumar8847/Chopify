"""Phase 5: an approval-gated, resumable upload queue for YouTube Shorts.

Life of an upload (one entry per rendered clip, keyed by the file's SHA-256):

    draft      - created when the user opens "Publish"; metadata is editable.
    queued     - ONLY after the user explicitly approves this clip.
    uploading  - a live worker holds this upload's lock and is sending it. When
                 that worker is gone the entry goes back to queued.
    uploaded   - YouTube returned the video id. Never uploaded again.
    quota_wait - the daily quota is used up; waits for the next quota day.
    failed     - with next_attempt: a temporary problem, retried by itself;
                 without: YouTube refused it, or it needs a change from you.
    needs_attention - YouTube may already have the video but cannot confirm it.
                 Never sent again until the user says it is not on the channel.
    cancelled  - the user withdrew it before it finished.

``stage(entry)`` turns this saved state into what the user reads.

Nothing is ever uploaded without approval: ``approve(..., confirm=True)`` is
the only way into the queue, and every entry records when it was approved.

Uploads use the YouTube Data API v3 resumable protocol (videos.insert,
uploadType=resumable). The session URI is saved before any bytes are sent, so
after a crash, restart or network drop the upload asks YouTube how much
arrived and continues from there - and if YouTube already finished it, the
entry is simply marked uploaded. That, plus refusing a file whose fingerprint
is already uploaded, is what prevents duplicates. Once the last part was sent
(``final_sent``, kept until a new session is opened) a missing session proves
nothing: the channel's own uploads are searched, and without a certain match
the entry needs attention instead of a new upload.

A session keeps the title and privacy it was opened with (``sent``). When they
were edited since, it is replaced - after the last part was sent only when
YouTube says the old upload is incomplete and the channel does not have it.

Quota (YouTube Data API v3, granular quota system since June 2026):
* videos.insert has its own bucket: 100 calls per day by default, each call
  1 unit. Every insert request counts, including failed ones and retries.
* Every other method (channels.list, ...) shares a separate bucket of 10,000
  units per day. search.list has a third bucket; Chopify does not use it.
* Chopify's own "uploads per day" safety limit (default 6) is separate from
  both and counts uploads started.
The quota day resets at midnight Pacific Time. The queue keeps a ledger of
all three, never starts an upload that would exceed any of them, and parks
entries in quota_wait when YouTube says a quota (or the channel's upload
limit) is exhausted.
"""
import hashlib
import json
import math
import re
import secrets
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlencode

import applog
import jsoncache
import projects
import publish_meta
import youtube_auth
import youtube_data
from ai import slots

UPLOAD_URI = "https://www.googleapis.com/upload/youtube/v3/videos"
QUEUE_FILE = "uploads.json"
USAGE_FILE = "upload_usage.json"
SETTINGS_FILE = "upload_settings.json"
STATES = ("draft", "queued", "uploading", "uploaded", "quota_wait", "failed",
          "needs_attention", "cancelled")
# This video is on its way to YouTube or may be there: never queue it again.
TAKEN = ("queued", "uploading", "uploaded", "needs_attention")
CHUNK = 8 * 1024 * 1024           # multiple of 256 KiB, as the API requires
DEFAULT_SETTINGS = {
    "upload_quota_calls": 100,     # videos.insert bucket (1 per call)
    "general_quota_units": 10000,  # all other methods (channels.list = 1)
    "max_uploads_per_day": 6,      # Chopify's own safety limit
    "privacy": "private",         # new uploads default to private
    "category_id": "22",
    "made_for_kids": False,
    "notify_subscribers": False,
}
SHORTS_MAX_SECONDS = 180
RETRY_ATTEMPTS = 5                # transient errors per run, with backoff
EMPTY_DAY = {"upload_calls": 0,          # videos.insert requests (upload bucket)
             "general_units": 0,         # other Data API methods (general bucket)
             "uploads_started": 0,       # sessions created (Chopify's limit)
             "upload_bucket_exhausted": False,
             "general_exhausted": False}
AUTO_RETRY_DELAY = 15 * 60        # then the worker tries again later
MAX_PAUSE = 64                    # longer waits free the lane for other clips
STALL_AFTER = 20 * 60             # no byte accepted for this long: let others go
SETTLE = 10 * 60                  # a last part sent this recently may still arrive
PROCESSED = ("processed", "failed", "rejected")      # YouTube's final answers
RETRYABLE_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "backendError",
                     "internalError"}
QUOTA_REASONS = {"quotaExceeded", "dailyLimitExceeded"}
CHANNEL_LIMIT_REASONS = {"uploadLimitExceeded"}
VISIBILITY = ("private", "unlisted", "public")       # least to most visible
CONSENT_OFF = "Auto-publish was turned off. Approve this clip to upload it."


class UploadError(ValueError):
    """A queue action the user asked for is not allowed."""


class StoreBusy(UploadError):
    """A saved file cannot be read or changed right now. Never "empty"."""


class _Transient(Exception):
    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


class _Stop(Exception):
    def __init__(self, state, message, retry_at=None, retryable=False):
        super().__init__(message)
        self.state, self.message = state, message
        self.retry_at, self.retryable = retry_at, retryable


# ------------------------------------------------------------- quota day

def _nth_sunday(year, month, n):
    day = datetime(year, month, 1, tzinfo=timezone.utc)
    first = day + timedelta(days=(6 - day.weekday()) % 7)
    return first + timedelta(weeks=n - 1)


def pacific_offset(ts):
    """UTC offset (hours) of US Pacific time at timestamp ``ts``.

    Daylight time runs from 2:00 local on the second Sunday of March to 2:00
    local on the first Sunday of November (no tz database needed).
    """
    moment = datetime.fromtimestamp(ts, timezone.utc)
    start = _nth_sunday(moment.year, 3, 2) + timedelta(hours=10)   # 02:00 PST
    end = _nth_sunday(moment.year, 11, 1) + timedelta(hours=9)     # 02:00 PDT
    return -7 if start <= moment < end else -8


def quota_day(ts):
    offset = pacific_offset(ts)
    return (datetime.fromtimestamp(ts, timezone.utc) + timedelta(hours=offset)).date().isoformat()


def next_quota_reset(ts):
    """Timestamp of the next midnight Pacific Time after ``ts``."""
    offset = pacific_offset(ts)
    local = datetime.fromtimestamp(ts, timezone.utc) + timedelta(hours=offset)
    midnight = datetime(local.year, local.month, local.day, tzinfo=timezone.utc) + timedelta(days=1)
    reset = (midnight - timedelta(hours=offset)).timestamp()
    # crossing a DST change: recompute with the offset in force at that moment
    return (midnight - timedelta(hours=pacific_offset(reset))).timestamp()


# ------------------------------------------------------------- helpers

def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def probe_clip(path):
    """(width, height, duration) via ffprobe."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height:format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, check=True).stdout
    data = json.loads(out)
    stream = (data.get("streams") or [{}])[0]
    return (int(stream.get("width") or 0), int(stream.get("height") or 0),
            float((data.get("format") or {}).get("duration") or 0))


def shorts_problem(width, height, duration):
    if not width or not height:
        return "The clip has no video stream."
    if width > height:
        return ("This clip is landscape. Shorts must be vertical or square: "
                "render the project in 9:16 first.")
    if duration > SHORTS_MAX_SECONDS + 0.5:
        return f"Shorts can be at most 3 minutes; this clip is {duration:.0f}s."
    return None


def _error_reason(body):
    try:
        error = json.loads(body.decode("utf-8")).get("error") or {}
    except (ValueError, UnicodeDecodeError, AttributeError):
        return "", ""
    reasons = [e.get("reason", "") for e in error.get("errors") or []]
    return (reasons[0] if reasons else error.get("status", "")), error.get("message", "")


def _atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    jsoncache.write_atomic(path, data)


def _read(path, default):
    try:
        return projects.read_json(path)
    except (FileNotFoundError, ValueError):
        return default
    except OSError as exc:
        raise StoreBusy(f"{path.name} could not be read; nothing was changed.") from exc


@contextmanager
def _os_lock(path, wait):
    """Yields whether this thread got the lock, across threads and processes.
    The operating system releases it when its process dies, however it dies."""
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait
    with open(path, "a+b") as handle:
        taken = slots._try_lock(handle)
        while not taken and time.monotonic() < deadline:
            time.sleep(0.02)
            taken = slots._try_lock(handle)
        try:
            yield taken
        finally:
            if taken:
                slots._unlock(handle)


def _is_due(entry, now):
    """Approved, and waiting for the worker at ``now``."""
    waiting = entry["state"] == "queued" or (
        entry["state"] in ("quota_wait", "failed") and entry.get("next_attempt"))
    return bool(entry.get("approved_at") and waiting
                and (entry.get("next_attempt") or 0) <= now)


def _maybe_accepted(entry):
    """Whether YouTube may have received the whole video. Records saved before
    ``final_sent`` existed count as "maybe" while they have a session."""
    return bool(entry.get("final_sent", entry.get("session")))


def _drop_session(entry):
    """Forget the upload session, but not that the video may exist."""
    entry.update(final_sent=_maybe_accepted(entry), session=None, progress=0.0, bytes_sent=0)


def _resource(meta, settings=DEFAULT_SETTINGS):
    """What YouTube is told about the video when its upload session is opened."""
    return {
        "snippet": {"title": meta["title"], "description": meta.get("description", ""),
                    "tags": meta.get("tags") or [],
                    "categoryId": meta.get("category_id", settings["category_id"])},
        "status": {"privacyStatus": meta.get("privacy", settings["privacy"]),
                   "selfDeclaredMadeForKids": bool(meta.get("made_for_kids", False)),
                   "embeddable": True},
    }


def _set_metadata(entry, cleaned):
    old = entry["metadata"]
    if entry.get("session") or _maybe_accepted(entry):
        entry.setdefault("sent", _resource(old))     # saved by an older version
    entry["metadata"] = {**cleaned, "source": old.get("source", "edited")}


def _sent_privacy(entry):
    """The privacy YouTube was told, when it is not the one chosen now."""
    sent = ((entry.get("sent") or {}).get("status") or {}).get("privacyStatus")
    return sent if sent != (entry.get("metadata") or {}).get("privacy") else None


def _exposed(entry):
    """YouTube shows the video to more people than the user chose, because it
    had the whole video before the choice was changed."""
    seen, asked = entry.get("privacy_status"), (entry.get("metadata") or {}).get("privacy")
    return bool(_sent_privacy(entry) and seen in VISIBILITY and asked in VISIBILITY
                and VISIBILITY.index(seen) > VISIBILITY.index(asked))


def stage(entry, now=None):
    """(key, label) for the user, from the saved state only."""
    state = entry["state"]
    if state == "uploading":
        now = time.time() if now is None else now
        if now - (entry.get("last_progress_at") or entry.get("updated") or now) > STALL_AFTER:
            return "stalled", "No progress"
        return ("uploading", "Uploading") if entry.get("session") else ("preparing", "Preparing")
    if state == "failed" and entry.get("next_attempt"):
        return "retry_scheduled", "Retry scheduled"
    if state == "uploaded":
        answer, seen = entry.get("youtube_status"), entry.get("privacy_status")
        if _exposed(entry) and answer not in ("failed", "rejected", "deleted"):
            return "needs_attention", (f"{seen.capitalize()} on YouTube, "
                                       f"you chose {entry['metadata']['privacy']}")
        if answer == "processed":
            labels = {"public": "Published", "unlisted": "Published (unlisted)",
                      "private": "On YouTube (private)"}
            return ("published", labels[seen]) if seen in labels else (
                "processing", "On YouTube, visibility not confirmed")
        return {"failed": ("failed", "YouTube could not process it"),
                "rejected": ("failed", "Rejected by YouTube"),
                "deleted": ("needs_attention", "Not found on YouTube")}.get(
                    answer, ("processing", "Processing on YouTube"))
    return {"draft": ("ready", "Ready to upload"), "queued": ("queued", "Queued"),
            "quota_wait": ("rate_limited", "Waiting for the daily limit"),
            "failed": ("failed", "Failed"), "cancelled": ("cancelled", "Withdrawn"),
            }.get(state, ("needs_attention", "Needs attention"))


# ------------------------------------------------------------- the queue

class UploadQueue:
    def __init__(self, account, directory=None, clock=time.time, sleep=time.sleep,
                 chunk_size=CHUNK, probe=probe_clip):
        self.account = account
        self.dir = Path(directory or account.dir)
        self.clock, self.sleep = clock, sleep
        self.chunk_size = chunk_size
        self.probe = probe
        self.lock = threading.RLock()
        # Whether the consent of an auto-published clip stands (set by AutoPublisher).
        self.consent_active = lambda entry: True
        account.quota_hook = self.record_api_call

    # ----------------------------------------------------------- storage
    def entries(self):
        """Every upload. A file that cannot be read raises StoreBusy: "empty"
        would make the worker forget the clips that wait."""
        with self.lock:
            path = self.dir / QUEUE_FILE
            try:
                return projects.read_json(path)["entries"] if path.exists() else []
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise StoreBusy("The upload queue file could not be read; nothing was "
                                "changed.") from exc

    def _save(self, entries):
        _atomic(self.dir / QUEUE_FILE, {"version": 1, "entries": entries})

    @contextmanager
    def _writing(self):
        """One writer at a time, also when two Studios share this folder."""
        with self.lock, _os_lock(self.dir / f"{QUEUE_FILE}.lock", 30) as mine:
            if not mine:
                raise StoreBusy("The upload queue is being changed by another Studio. "
                                "Try again.")
            yield

    def _mutate(self, entry_id, change):
        with self._writing():
            entries = self.entries()
            for entry in entries:
                if entry["id"] == entry_id:
                    result = change(entry)
                    entry["updated"] = self.clock()
                    self._save(entries)
                    return entry if result is None else result
        raise UploadError("Unknown upload.")

    def get(self, entry_id):
        for entry in self.entries():
            if entry["id"] == entry_id:
                return entry
        raise UploadError("Unknown upload.")

    def settings(self):
        stored = _read(self.dir / SETTINGS_FILE, {})
        return {**DEFAULT_SETTINGS, **{k: v for k, v in stored.items()
                                       if k in DEFAULT_SETTINGS}}

    def update_settings(self, changes):
        settings = self.settings()
        for key, value in (changes or {}).items():
            if key not in DEFAULT_SETTINGS:
                raise UploadError(f"Unknown upload setting: {key}")
            settings[key] = value
        for key in ("upload_quota_calls", "general_quota_units", "max_uploads_per_day"):
            value = settings[key]
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 10_000_000:
                raise UploadError(f"{key} must be a whole number.")
        publish_meta.clean({"title": "x", "privacy": settings["privacy"],
                            "category_id": settings["category_id"],
                            "made_for_kids": settings["made_for_kids"]})
        if not isinstance(settings["notify_subscribers"], bool):
            raise UploadError("notify_subscribers must be true or false.")
        _atomic(self.dir / SETTINGS_FILE, settings)
        return settings

    def _today(self, ledger, day):
        raw = ledger.get(day) or {}
        return {key: raw.get(key, default) for key, default in EMPTY_DAY.items()}

    def usage(self):
        """Today's use of each quota bucket and of Chopify's own limit.

        The quota day is the Pacific Time calendar day (YouTube resets every
        bucket at midnight PT).
        """
        day = quota_day(self.clock())
        today = self._today(_read(self.dir / USAGE_FILE, {}), day)
        settings = self.settings()
        upload_left = max(0, settings["upload_quota_calls"] - today["upload_calls"])
        general_left = max(0, settings["general_quota_units"] - today["general_units"])
        app_left = max(0, settings["max_uploads_per_day"] - today["uploads_started"])
        blocked = None
        if today["upload_bucket_exhausted"] or upload_left < 1:
            blocked = "upload_quota"
        elif app_left < 1:
            blocked = "app_limit"
        return {"day": day, **today,
                "upload_quota_calls": settings["upload_quota_calls"],
                "upload_calls_left": upload_left,
                "general_quota_units": settings["general_quota_units"],
                "general_units_left": general_left,
                "max_uploads_per_day": settings["max_uploads_per_day"],
                "app_uploads_left": app_left,
                "uploads_left_today": 0 if blocked else min(upload_left, app_left),
                "blocked_by": blocked,
                "resets_at": next_quota_reset(self.clock())}

    def record_api_call(self, bucket, units):
        """quota_hook for the account: one Data API request is about to be sent."""
        if bucket == youtube_auth.UPLOAD_BUCKET:
            self._record_usage(upload_calls=units)
        else:
            self._record_usage(general_units=units)

    def _record_usage(self, upload_calls=0, general_units=0, uploads_started=0,
                      upload_bucket_exhausted=None, general_exhausted=None):
        with self._writing():
            day = quota_day(self.clock())
            ledger = _read(self.dir / USAGE_FILE, {})
            today = self._today(ledger, day)
            today["upload_calls"] += upload_calls
            today["general_units"] += general_units
            today["uploads_started"] += uploads_started
            if upload_bucket_exhausted is not None:
                today["upload_bucket_exhausted"] = upload_bucket_exhausted
            if general_exhausted is not None:
                today["general_exhausted"] = general_exhausted
            ledger[day] = today
            for old in sorted(ledger)[:-14]:      # keep two weeks
                ledger.pop(old)
            _atomic(self.dir / USAGE_FILE, ledger)

    # ----------------------------------------------------------- user actions
    def draft(self, project_id, clip_path, metadata, extra=None):
        """Create (or return the existing) entry for a rendered clip."""
        clip_path = Path(clip_path).resolve()
        if not clip_path.is_file():
            raise UploadError("Rendered clip not found.")
        digest = file_sha256(clip_path)
        with self._writing():
            entries = self.entries()
            for entry in entries:
                if entry["sha256"] == digest and entry["state"] != "cancelled":
                    return entry
            entry = {"id": secrets.token_hex(8), "project_id": project_id,
                     "file": str(clip_path), "name": clip_path.name,
                     "sha256": digest, "size": clip_path.stat().st_size,
                     "state": "draft", "metadata": metadata, "created": self.clock(),
                     "updated": self.clock(), "approved_at": None, "session": None,
                     "progress": 0.0, "attempts": 0, "next_attempt": None,
                     "error": None, "video_id": None, "url": None,
                     **(extra or {})}
            entries.append(entry)
            self._save(entries)
            return entry

    def update_metadata(self, entry_id, metadata):
        cleaned = publish_meta.clean(metadata, self.settings())

        def change(entry):
            if entry["state"] in ("uploading", "uploaded", "needs_attention"):
                raise UploadError("This clip is already uploading or uploaded, or may be.")
            if _is_due(entry, math.inf):
                # Changing approved metadata withdraws the approval, also while
                # the clip waits for a retry: nothing goes up unseen.
                entry.update(state="draft", approved_at=None, next_attempt=None)
            _set_metadata(entry, cleaned)
        return self._mutate(entry_id, change)

    def approve(self, entry_id, metadata=None, confirm=False, consent_id=None):
        """The user's explicit go-ahead for ONE clip. Nothing else queues uploads.
        ``consent_id``: given by auto-publish, and valid only while that is on."""
        if confirm is not True:
            raise UploadError("Uploading needs explicit confirmation.")
        if not self.account.status().get("connected"):
            raise UploadError("Connect a YouTube channel first.")
        entry = self.get(entry_id)
        cleaned = publish_meta.clean(metadata if metadata is not None else entry["metadata"],
                                     self.settings())
        path = Path(entry["file"])
        if not path.is_file():
            raise UploadError("The rendered clip no longer exists.")
        if file_sha256(path) != entry["sha256"]:
            raise UploadError("The clip changed since it was added. Open Publish again.")
        problem = shorts_problem(*self.probe(path))
        if problem:
            raise UploadError(problem)
        for other in self.entries():
            if other["sha256"] == entry["sha256"] and other["id"] != entry_id \
                    and other["state"] in TAKEN:
                raise UploadError("This clip is already queued or uploaded.")

        def change(item):
            if item["state"] == "uploaded":
                raise UploadError(f"Already uploaded: {item['url']}")
            if item["state"] in ("queued", "uploading"):
                raise UploadError("This clip is already queued.")
            if item["state"] == "needs_attention":
                raise UploadError("This video may already be on YouTube. Check that first.")
            _set_metadata(item, cleaned)
            item.update(state="queued", approved_at=self.clock(), error=None,
                        next_attempt=None, attempts=0, consent_id=consent_id, check_only=False)
        return self._mutate(entry_id, change)

    def retry(self, entry_id, confirm_absent=False):
        """Run the same upload again: same entry, session, video and metadata.

        ``confirm_absent``: the user checked that a needs_attention video is not
        on the channel. Only then may it be sent again from the start.
        """
        def change(entry):
            if entry["state"] not in ("failed", "quota_wait", "needs_attention", "queued",
                                      "uploading"):
                raise UploadError("Only waiting, interrupted or failed uploads can be retried.")
            if not entry.get("approved_at"):
                raise UploadError("Approve this upload first.")
            if confirm_absent and entry["state"] == "needs_attention":
                # The user's own decision: it no longer depends on auto-publish.
                entry.update(confirmed_absent=True, check_only=False, consent_id=None)
            entry.update(state="queued", next_attempt=None, error=None, attempts=0)
        self.get(entry_id)
        with self._claim(entry_id) as free:
            if not free:
                raise UploadError("This upload is running right now.")
            return self._mutate(entry_id, change)

    def resolve(self, entry_id, video_id):
        """The user found a needs_attention video on their channel: record it."""
        if self.get(entry_id)["state"] != "needs_attention":
            raise UploadError("Only an upload that needs attention can be linked to a video.")
        data = youtube_data.DataClient(self.account)
        try:
            found, channel = data.video(video_id), data.own_channel()
        except youtube_data.DataApiError as exc:
            raise UploadError(str(exc)) from exc
        if not found or found["channel_id"] != channel["id"]:
            raise UploadError("That video is not on the connected channel.")
        if any(e.get("video_id") == video_id for e in self.entries()):
            raise UploadError("That video already belongs to another clip.")
        self._finish(entry_id, {"id": video_id})
        return self.get(entry_id)

    def cancel(self, entry_id):
        def change(entry):
            if entry["state"] in ("uploaded", "uploading"):
                raise UploadError("An upload in progress or finished cannot be cancelled here.")
            if entry["state"] == "needs_attention" or _maybe_accepted(entry):
                raise UploadError("YouTube may already have this video. Press Retry or Upload: "
                                  "Chopify checks first.")
            entry.update(state="cancelled", next_attempt=None)
        return self._mutate(entry_id, change)

    def withdraw(self, entry_id):
        """Auto-publish was turned off for this clip: True when it is a draft again.

        One YouTube may already have is only looked for (``check_only``). The
        attempt that is running finishes; it is not repeated when it fails.
        """
        def change(entry):
            if entry["state"] not in ("queued", "quota_wait", "failed", "uploading",
                                      "needs_attention"):
                return False
            if entry["state"] in ("uploading", "needs_attention") or _maybe_accepted(entry):
                entry["check_only"] = True
                return False
            entry.update(state="draft", approved_at=None, next_attempt=None, error=CONSENT_OFF)
            return True
        return self._mutate(entry_id, change)

    def _consented(self, entry):
        return not entry.get("consent_id") or self.consent_active(entry)

    # ----------------------------------------------------------- worker
    def due(self):
        now = self.clock()
        return [e for e in sorted(self.entries(), key=lambda e: e.get("approved_at") or 0)
                if _is_due(e, now)]

    def next_wakeup(self):
        """When the worker must run again, or None. Covers every unfinished entry:
        one that is left out here is never picked up again."""
        now, times = self.clock(), []
        for entry in self.entries():
            if entry["state"] == "uploading":
                times.append(now + 15)       # its worker may die
            elif _is_due(entry, math.inf):
                times.append(entry.get("next_attempt") or now)
            elif self._unverified(entry):
                times.append(entry.get("next_check") or now)
        return min(times) if times else None

    def _claim(self, entry_id, wait=0.0):
        """Own one upload. Held while it is sent, and only for that upload."""
        return _os_lock(self.dir / "upload_locks" / f"{entry_id}.lock", wait)

    def release_interrupted(self):
        """Entries whose worker is gone (crash, restart) are queued again, with
        their session and progress, so "uploading" always means a live worker."""
        def change(entry):
            if entry["state"] == "uploading":
                entry["state"] = "queued"
        for entry in self.entries():
            if entry["state"] == "uploading":
                with self._claim(entry["id"]) as free:
                    if free:
                        self._mutate(entry["id"], change)

    def process(self, progress=None, stop=lambda: False):
        """Upload due entries in approval order until none is left, including
        clips approved meanwhile. Each is tried once per call. Returns ids done.
        Raises StoreBusy when the queue cannot be read: the caller tries later."""
        done, tried = [], set()
        self.release_interrupted()
        while not stop():
            entry = next((e for e in self.due() if e["id"] not in tried), None)
            if entry is None:
                break
            tried.add(entry["id"])
            try:
                with self._claim(entry["id"], 1.0) as mine:
                    if mine and self._run(entry["id"], progress):
                        done.append(entry["id"])
            except Exception as exc:        # noqa: BLE001 - never stops the other clips
                applog.error("upload.job", "An upload's state could not be saved", exc=exc,
                             entry=entry["id"])
        return done

    def _run(self, entry_id, progress):
        def begin(entry):
            if not _is_due(entry, self.clock()):
                return False                 # withdrawn, or finished by another worker
            entry.update(state="uploading", error=None, next_attempt=None,
                         last_progress_at=self.clock())
            return True
        if not self._consented(self.get(entry_id)) and self.withdraw(entry_id):
            return False
        if not self._mutate(entry_id, begin):
            return False
        try:
            self._upload_with_retries(entry_id, progress)
            return True
        except _Stop as exc:
            stop = exc
        except StoreBusy:
            raise                           # its state is safe: released and resumed soon
        except Exception as exc:            # noqa: BLE001 - never stops the other clips
            applog.error("upload.job", "Upload stopped by an unexpected error", exc=exc,
                         entry=entry_id)
            stop = _Stop("failed", f"Unexpected error ({exc.__class__.__name__}); see the log. "
                         "Chopify will retry automatically.",
                         self.clock() + AUTO_RETRY_DELAY, retryable=True)

        def end(entry):
            entry.update(state=stop.state, error=stop.message, next_attempt=stop.retry_at,
                         retryable=stop.retryable)
            if stop.state == "draft":       # not on YouTube, and no longer approved
                entry.update(approved_at=None, check_only=False, session=None,
                             final_sent=False, progress=0.0, bytes_sent=0)
        self._mutate(entry_id, end)
        if stop.state == "quota_wait":
            self._park_unstarted(stop)
        return False

    def _park_unstarted(self, stop):
        """Clips without a session would hit the same limit: they wait with the
        same reason. Started ones need no new videos.insert call and go on."""
        def change(entry):
            if _is_due(entry, self.clock()) and not entry.get("session"):
                entry.update(error=stop.message, next_attempt=stop.retry_at)
        for entry in self.due():
            self._mutate(entry["id"], change)

    def _upload_with_retries(self, entry_id, progress):
        delay, failures = 2.0, 0
        while True:
            self._mutate(entry_id, lambda e: e.update(attempts=e.get("attempts", 0) + 1))
            sent = self.get(entry_id).get("bytes_sent") or 0
            try:
                return self._upload(entry_id, progress)
            except (_Transient, OSError, StoreBusy, youtube_auth.AuthUnavailable) as exc:
                entry = self.get(entry_id)
                if (entry.get("bytes_sent") or 0) > sent:
                    delay, failures = 2.0, 0        # it moved: a new problem, not the same one
                failures += 1
                asked = getattr(exc, "retry_after", 0)
                stalled = self.clock() - (entry.get("last_progress_at") or 0) > STALL_AFTER
                if failures >= RETRY_ATTEMPTS or asked > MAX_PAUSE or stalled:
                    raise _Stop("failed", f"Temporary YouTube or network problem: {exc}. "
                                "Chopify will retry automatically.",
                                self.clock() + max(AUTO_RETRY_DELAY, asked), retryable=True)
                self.sleep(max(min(delay, MAX_PAUSE), asked))
                delay *= 2
            except youtube_auth.AuthError as exc:
                raise _Stop("failed", str(exc))

    def _upload(self, entry_id, progress):
        entry = self.get(entry_id)
        path = Path(entry["file"])
        if not path.is_file():
            raise _Stop("failed", "The rendered clip no longer exists.")
        size = path.stat().st_size
        if size != entry["size"] or file_sha256(path) != entry["sha256"]:
            raise _Stop("failed", "The clip changed after approval; approve it again.")
        offset, incomplete = 0, False
        edited = bool(entry.get("sent")
                      and entry["sent"] != _resource(entry["metadata"], self.settings()))
        replace = edited or entry.get("check_only")      # send no more to this session
        if entry.get("session") and replace and not _maybe_accepted(entry):
            self._mutate(entry_id, _drop_session)        # never got its last part: no video
            entry = self.get(entry_id)
        if entry.get("session"):
            outcome, value = self._session_status(entry, size)
            if outcome == "done":
                return self._finish(entry_id, value)
            if outcome == "resume" and (value >= size or not replace):
                offset = value
                self._save_progress(entry_id, offset, size)
            elif outcome == "resume":
                incomplete = True
                settled = SETTLE + (entry.get("final_sent_at")
                                    or entry.get("last_progress_at") or 0)
                if self.clock() < settled:
                    raise _Stop("failed", "YouTube may still be receiving the earlier attempt. "
                                "Chopify first makes sure that it did not arrive.",
                                settled, retryable=True)
            else:
                self._mutate(entry_id, _drop_session)
            entry = self.get(entry_id)
        if incomplete or not entry.get("session"):
            if _maybe_accepted(entry):
                video, absent, hint = self._find_on_channel(entry)
                if video:
                    return self._finish(entry_id, video)
                if not (incomplete and absent) and not entry.get("confirmed_absent"):
                    raise _Stop("needs_attention", self._uncertain(entry, hint))
            self._start_session(entry_id, size)
            entry = self.get(entry_id)
        with open(path, "rb") as handle:
            while offset < size:
                handle.seek(offset)
                chunk = handle.read(self.chunk_size)
                end = offset + len(chunk) - 1
                if end == size - 1:
                    # From here on a lost answer may hide a finished video.
                    self._mutate(entry_id, lambda e: e.update(
                        final_sent=True, final_sent_at=self.clock()))
                status, headers, body = self.account.authorized(
                    "PUT", entry["session"], {
                        "Content-Length": str(len(chunk)),
                        "Content-Type": "video/mp4",
                        "Content-Range": f"bytes {offset}-{end}/{size}"}, chunk, 600)
                if status == 308:
                    before, offset = offset, _received(headers)
                    self._save_progress(entry_id, offset, size)
                    if progress:
                        progress(entry_id, offset / size)
                    asked = _retry_after(headers, self.clock())
                    if offset <= before or asked:
                        raise _Transient("YouTube did not take the next part yet", asked)
                elif status in (200, 201):
                    return self._finish(entry_id, youtube_auth._json(body))
                elif status in (404, 410):
                    # After a last part this may be how a finished upload answers:
                    # the next round looks at the channel before anything is sent.
                    self._mutate(entry_id, _drop_session)
                    raise _Transient("upload session expired")
                else:
                    self._api_error(status, body, headers)
        # every byte sent but no final answer: ask YouTube once more
        outcome, value = self._session_status(self.get(entry_id), size)
        if outcome == "done":
            return self._finish(entry_id, value)
        raise _Transient("YouTube did not confirm the upload")

    def _save_progress(self, entry_id, offset, size):
        def change(entry):
            if offset > (entry.get("bytes_sent") or 0):
                entry["last_progress_at"] = self.clock()
            entry.update(bytes_sent=offset, progress=round(offset / size, 4),
                         final_sent=_maybe_accepted(entry) or offset >= size)
        self._mutate(entry_id, change)

    @staticmethod
    def _uncertain(entry, hint):
        """Why a person has to look before this clip may be sent again."""
        was = _sent_privacy(entry)
        return " ".join(filter(None, [
            "YouTube may already have this video: the confirmation of its last part was lost.",
            hint, f"If it is there, it is {was}, as you chose first." if was else "",
            "Auto-publish is off: nothing is sent unless you upload it again."
            if entry.get("check_only") else ""]))

    def _find_on_channel(self, entry):
        """(video or None, whether it is certainly not there, what to tell the
        user) from the channel's newest uploads.

        Only a video of exactly this file size and title, uploaded after the
        session was opened and not used by another clip, counts as this one.
        Temporary problems raise _Transient. When YouTube refuses to answer,
        asking again does not help, so the user has to look.
        """
        def ask(question):
            try:
                return question(), ""
            except youtube_data.DataApiError as exc:
                if not exc.temporary:
                    return None, str(exc)
                wait = next_quota_reset(self.clock()) - self.clock() if exc.quota else 0
                raise _Transient("could not check whether the video is already there "
                                 f"({exc})", wait) from exc
        data = youtube_data.DataClient(self.account)
        since = (entry.get("session_started_at") or entry.get("approved_at") or 0) - 3600
        known = {e.get("video_id") for e in self.entries()}
        sent = (entry.get("sent") or {}).get("snippet") or entry["metadata"]
        title = " ".join(sent["title"].split())
        uploads, refused = ask(lambda: data.own_uploads(50)[1])
        if uploads is None:
            return None, False, (f"Chopify could not look at the channel: {refused} Check YouTube "
                                 "Studio; only upload again if it is not there.")
        recent = [v for v in uploads if v["id"] not in known
                  and _timestamp(v["published_at"]) >= since]
        sizes, refused = ask(lambda: data.file_sizes([v["id"] for v in recent]))
        sizes = sizes or {}
        note = f" (The file sizes could not be compared: {refused})" if refused else ""
        titled = [v for v in recent if " ".join(v["title"].split()) == title]
        exact = [v for v in titled if sizes.get(v["id"]) == entry["size"]]
        if len(exact) == 1:
            return exact[0], False, ""
        likely = titled or [v for v in recent if sizes.get(v["id"]) == entry["size"]]
        if likely:
            return None, False, ("It may be " + " or ".join(v["url"] for v in likely[:3])
                                 + ". Check, then link it or upload again." + note)
        return None, not refused, ("It is not among the channel's newest uploads. Check YouTube "
                                   "Studio; only upload again if it is not there." + note)

    def _start_session(self, entry_id, size):
        entry = self.get(entry_id)
        if entry.get("check_only") or not self._consented(entry):
            raise _Stop("draft", CONSENT_OFF)
        usage, settings = self.usage(), self.settings()
        if usage["blocked_by"] == "upload_quota":
            raise _Stop("quota_wait", "Today's YouTube upload quota (videos.insert "
                        f"calls: {usage['upload_calls']} of {usage['upload_quota_calls']}) "
                        "is used up; this clip uploads automatically after the "
                        "reset at midnight Pacific Time.", usage["resets_at"])
        if usage["blocked_by"] == "app_limit":
            raise _Stop("quota_wait", "Chopify's limit of "
                        f"{usage['max_uploads_per_day']} upload(s) per day is reached; "
                        "this clip uploads automatically after midnight Pacific Time.",
                        usage["resets_at"])
        resource = _resource(entry["metadata"], settings)
        query = urlencode({"uploadType": "resumable", "part": "snippet,status",
                           "notifySubscribers": str(bool(settings["notify_subscribers"])).lower()})
        status, headers, body = self.account.authorized(
            "POST", f"{UPLOAD_URI}?{query}", {
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Length": str(size),
                "X-Upload-Content-Type": "video/mp4"},
            json.dumps(resource).encode("utf-8"), 120)
        # (the insert call itself was counted in the upload bucket by the
        # account's quota hook, before it was sent - even if it fails)
        if status == 200 and not headers.get("location"):
            raise _Transient("YouTube opened no upload session")
        if status != 200:
            self._api_error(status, body, headers)
        self._record_usage(uploads_started=1)       # Chopify's daily limit
        session = headers["location"]
        self._mutate(entry_id, lambda e: e.update(
            session=session, sent=resource, progress=0.0, bytes_sent=0, state="uploading",
            session_started_at=self.clock(), last_progress_at=self.clock(),
            final_sent=False, confirmed_absent=False))

    def _session_status(self, entry, size):
        status, headers, body = self.account.authorized(
            "PUT", entry["session"], {"Content-Length": "0",
                                      "Content-Range": f"bytes */{size}"}, b"", 60)
        if status in (200, 201):
            return "done", youtube_auth._json(body)
        if status == 308:
            return "resume", _received(headers)
        if status in (404, 410):
            return "expired", None
        try:
            self._api_error(status, body, headers)
        except _Stop as refused:
            if refused.state != "failed" or not _maybe_accepted(entry):
                raise
            if entry.get("confirmed_absent"):
                return "expired", None          # the user looked; leave this session
            raise _Stop("needs_attention", self._uncertain(
                entry, f"Asking about it did not help: {refused.message}")) from refused

    # ------------------------------------------------- verification
    VERIFY_BATCH = 50                 # videos.list accepts up to 50 ids

    def _unverified(self, entry):
        """Uploaded, and YouTube has not given its final answer yet, which includes
        who can see it. A video that is "not found" at first may only be new."""
        if entry["state"] != "uploaded" or not entry.get("video_id"):
            return False
        answer = entry.get("youtube_status")
        if answer == "deleted":
            return self.clock() - (entry.get("uploaded_at") or 0) < 3600
        if answer == "processed":
            return _exposed(entry) or entry.get("privacy_status") not in VISIBILITY
        return answer not in PROCESSED

    def to_verify(self):
        now = self.clock()
        return [e["id"] for e in self.entries()
                if self._unverified(e) and (e.get("next_check") or 0) <= now]

    def check_processing(self):
        """Ask about videos YouTube is still processing, less often as they age.
        However long it takes they stay "processing", never failed or published."""
        ids = self.to_verify()
        try:
            if ids:
                self.verify_uploaded(ids)
        finally:
            now = self.clock()
            for entry_id in ids:
                self._mutate(entry_id, lambda e: e.update(next_check=now + min(
                    6 * 3600, max(60, (now - (e.get("uploaded_at") or 0)) / 4))))

    def verify_uploaded(self, entry_ids):
        """Ask YouTube for the current status of uploaded videos.

        One videos.list call (1 general quota unit) per 50 videos. Each
        entry gets ``youtube_status``: processed | uploaded (still
        processing) | failed | rejected | deleted (not found), plus
        ``verified_at``. Raises UploadError when YouTube cannot be asked;
        callers treat that as "uncertain" and keep every file.
        """
        entries = {e["id"]: e for e in self.entries()}
        wanted = [entries[i] for i in entry_ids if i in entries
                  and entries[i].get("state") == "uploaded" and entries[i].get("video_id")]
        results = {}
        for start in range(0, len(wanted), self.VERIFY_BATCH):
            batch = wanted[start:start + self.VERIFY_BATCH]
            ids = ",".join(e["video_id"] for e in batch)
            try:
                status, _, body = self.account.authorized(
                    "GET", f"{youtube_auth.API}/videos?{urlencode({'part': 'status', 'id': ids})}",
                    None, None, 60)
            except Exception as exc:
                raise UploadError(f"YouTube could not be asked about the uploads: {exc}") from exc
            if status != 200:
                reason, message = _error_reason(body)
                raise UploadError(f"YouTube could not confirm the uploads "
                                  f"(HTTP {status} {reason or ''} {message or ''}).".strip())
            found = {item.get("id"): item.get("status") or {}
                     for item in json.loads(body.decode("utf-8")).get("items") or []}
            for entry in batch:
                info = found.get(entry["video_id"])
                value = "deleted" if info is None else str(info.get("uploadStatus") or "unknown")
                results[entry["id"]] = value
                info = info or {}
                reason = info.get("failureReason") or info.get("rejectionReason")

                def change(e, v=value, i=info, r=reason):
                    e.update(youtube_status=v, verified_at=self.clock(),
                             privacy_status=i.get("privacyStatus"),
                             error=f"YouTube reported: {r}" if r else None)
                    if not r and _exposed(e):
                        e["error"] = ("YouTube had the whole video before you changed its "
                                      "privacy. Change it in YouTube Studio.")
                self._mutate(entry["id"], change)
        return results

    def _finish(self, entry_id, video):
        video_id = video.get("id")
        if not video_id:
            raise _Transient("YouTube answered without a video id")
        url = f"https://www.youtube.com/shorts/{video_id}"
        self._mutate(entry_id, lambda e: e.update(
            state="uploaded", video_id=video_id, url=url, progress=1.0,
            session=None, error=None, next_attempt=None, uploaded_at=self.clock(),
            bytes_sent=e["size"], last_progress_at=self.clock(), next_check=None,
            youtube_status=(video.get("status") or {}).get("uploadStatus"),
            privacy_status=(video.get("status") or {}).get("privacyStatus")
            or video.get("privacy_status")))
        return video_id

    def _api_error(self, status, body, headers):
        reason, message = _error_reason(body)
        if status >= 500 or reason in RETRYABLE_REASONS or status == 429:
            raise _Transient(f"HTTP {status} {reason}".strip(),
                             _retry_after(headers, self.clock()))
        if reason in QUOTA_REASONS:
            # The queue only calls videos.insert and its upload session, so
            # the exhausted bucket is the upload bucket.
            self._record_usage(upload_bucket_exhausted=True)
            raise _Stop("quota_wait", "YouTube says today's upload quota is used up; "
                        "the upload continues after the reset at midnight Pacific Time.",
                        next_quota_reset(self.clock()))
        if reason in CHANNEL_LIMIT_REASONS:
            raise _Stop("quota_wait", "This channel reached YouTube's daily upload "
                        "limit; Chopify will try again in 24 hours.",
                        self.clock() + 24 * 3600)
        if status == 401:
            raise _Stop("failed", "YouTube rejected the sign-in. Connect the channel again.")
        hint = {"invalidTitle": "Edit the title.",
                "invalidDescription": "Edit the description.",
                "invalidTags": "Edit the tags.",
                "forbidden": "This account may not upload to this channel.",
                "youtubeSignupRequired": "Create a YouTube channel for this account first."}
        raise _Stop("failed", f"YouTube refused the upload ({reason or status}): "
                    f"{message or ''} {hint.get(reason, '')}".strip())


def _received(headers):
    """Next byte to send, from a 308 Range header ("bytes=0-1234")."""
    match = re.search(r"bytes=0-(\d+)", headers.get("range", ""))
    return int(match.group(1)) + 1 if match else 0


def _retry_after(headers, now):
    """Seconds YouTube asked to wait (a number or an HTTP date), else 0."""
    value = str(headers.get("retry-after") or "").strip()
    try:
        return max(0.0, float(value) if value.isdigit()
                   else parsedate_to_datetime(value).timestamp() - now)
    except (TypeError, ValueError):
        return 0.0


def _timestamp(text):
    """Unix time of an API date like 2026-12-03T17:15:07Z (0 when unreadable)."""
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0
