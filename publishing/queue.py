"""Persistent publishing jobs: one per clip and destination.

Jobs live in ``<config>/publishing/jobs.json`` (no tokens: credentials stay in
the vault). Each job saves every remote ID (container, media, publish id...)
before its next step, so after a Studio restart the worker resumes from the
last confirmed step. Rules:

* duplicate protection: a clip (by SHA-256) is published once per platform
  and account; a second request returns the existing job,
* destinations are independent: one failing never touches the others,
* only errors known to be safe (rate limits, failures before anything was
  created) are retried, with exponential backoff; a post request whose
  answer was lost becomes "Needs attention" and is retried only when the
  user confirms they checked the platform,
* once a publish request has been sent (``publish_sent``/``post_sent`` in the
  job), the job is "committed": a later error, a crash or running out of
  retries makes it "Publication status unknown", never "Failed", and the same
  clip cannot be queued again for that account until it is resolved.
"""
import copy
import hashlib
import secrets
import threading
import time
from pathlib import Path

import applog
import jsoncache
import projects
from publishing import status as S
from publishing.base import PublishError, UnknownOutcome

MAX_ATTEMPTS = 6
BACKOFF_BASE = 30
BACKOFF_MAX = 3600
HISTORY_KEEP = 2000


COMMIT_MARKERS = ("publish_sent", "post_sent")


def committed(job):
    """A publish request was sent and not confirmed refused: the post may exist."""
    remote = job.get("remote") or {}
    return any(remote.get(k) for k in COMMIT_MARKERS)


def provider_failed(job):
    """The provider reported the target failed after a publish request. Its
    docs do not promise that a failed target is not on the network, so the
    job is never retried and the clip is not published again to that account
    through Chopify: you check the account and use the manual export."""
    return bool((job.get("remote") or {}).get("provider_failed"))


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class PublishQueue:
    def __init__(self, directory, adapters, clock=time.time):
        self.path = Path(directory) / "jobs.json"
        self.adapters = adapters
        self.clock = clock
        self.lock = threading.RLock()
        self.running = threading.Lock()

    # ------------------------------------------------------------ storage
    def jobs(self):
        try:
            with self.lock:         # Windows cannot replace a file that is being read
                return self._load()
        except ValueError:
            return []

    def _load(self):
        """jobs() before a write: an unreadable file stops the write instead of
        being replaced by an empty queue, which would forget what was posted."""
        try:
            data = projects.read_json(self.path) if self.path.exists() else []
        except (OSError, ValueError):
            data = None
        if not isinstance(data, list):
            raise ValueError("The publishing jobs file could not be read; nothing was changed.")
        return data

    def _save(self, jobs):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        jsoncache.write_atomic(self.path, jobs[-HISTORY_KEEP:])

    def get(self, job_id):
        for job in self.jobs():
            if job["id"] == job_id:
                return job
        raise KeyError("Publishing job not found.")

    def _mutate(self, job_id, change):
        with self.lock:
            jobs = self._load()
            for job in jobs:
                if job["id"] == job_id:
                    change(job)
                    job["updated"] = self.clock()
                    job["label"] = S.JOB_LABELS.get(job["state"], job["state"])
                    self._save(jobs)
                    return copy.deepcopy(job)
        raise KeyError("Publishing job not found.")

    def _event(self, job, text):
        job.setdefault("history", []).append({"at": self.clock(), "event": str(text)[:300]})

    # ------------------------------------------------------------ submit
    def submit(self, platform, project_id, clip_name, file, account, options, sha256=None):
        """A new job, or the existing one for the same clip/platform/account."""
        sha256 = sha256 or file_sha256(file)
        account_id = str((account or {}).get("id") or "")
        key = hashlib.sha256(f"{platform}|{account_id}|{sha256}".encode()).hexdigest()
        with self.lock:
            jobs = self._load()
            for job in jobs:
                if job.get("key") == key and (job["state"] not in (S.FAILED, S.CANCELLED)
                                              or committed(job) or provider_failed(job)):
                    return {**copy.deepcopy(job), "duplicate": True}
            job = {"id": secrets.token_hex(8), "key": key, "platform": platform,
                   "project_id": project_id, "clip": clip_name, "file": str(file),
                   "sha256": sha256, "account": account or {}, "options": options,
                   "state": S.READY, "label": S.JOB_LABELS[S.READY], "detail": "Queued",
                   "remote": {}, "result": {}, "error": None, "attempts": 0,
                   "next_at": self.clock(), "created": self.clock(), "updated": self.clock(),
                   "history": [], "progress": None}
            self._event(job, "queued after your confirmation")
            jobs.append(job)
            self._save(jobs)
            return copy.deepcopy(job)

    # ------------------------------------------------------------ user actions
    def retry(self, job_id, confirm_checked=False):
        def change(job):
            if job["state"] == S.NEEDS_ATTENTION and not confirm_checked:
                raise ValueError("Check the platform first: the post may already exist. "
                                 "Confirm you checked to retry.")
            if job["state"] == S.UNKNOWN_PUBLICATION:
                # "Check again": the worker only reads the post the provider
                # holds. A confirmation from you changes nothing: a missing post
                # on the network is not proof the request failed, so this job
                # never makes a new post.
                job["remote"]["reconcile"] = True
                job.update(state=S.PROCESSING, error=None, attempts=0, next_at=self.clock(),
                           detail="Checking the post again")
                self._event(job, "checked again by you")
                return
            if job["state"] not in (S.FAILED, S.RATE_LIMITED, S.NEEDS_ATTENTION):
                raise ValueError("Only failed, rate-limited or attention jobs can be retried.")
            if provider_failed(job):
                raise ValueError(
                    "This publication is not retried: the provider reported it failed, but "
                    "that does not prove it is not on the account, and publishing again could "
                    "post it twice. Check the account; if the post is not there, post the clip "
                    "from the manual export package.")
            if job["state"] == S.NEEDS_ATTENTION:
                for key in ("post_sent", "publish_sent"):
                    job["remote"].pop(key, None)
            job.update(state=S.READY, error=None, attempts=0, next_at=self.clock(),
                       detail="Queued again")
            self._event(job, "retried by you" + (" after checking" if confirm_checked else ""))
        return self._mutate(job_id, change)

    def follow(self, job_id, event):
        """Read a YouTube upload's state again (its own queue does the work)."""
        def change(job):
            job.update(state=S.QUEUED, error=None, attempts=0, next_at=self.clock(),
                       detail="Queued again")
            self._event(job, event)
        return self._mutate(job_id, change)

    def cancel(self, job_id):
        def change(job):
            if job["state"] not in (S.READY, S.QUEUED, S.RATE_LIMITED, S.FAILED,
                                    S.NEEDS_ATTENTION):
                raise ValueError("Only jobs that have not started uploading can be cancelled.")
            job.update(state=S.CANCELLED, next_at=None, detail="Cancelled by you")
            self._event(job, "cancelled by you")
        return self._mutate(job_id, change)

    # ------------------------------------------------------------ worker
    def due(self):
        now = self.clock()
        return [j for j in self.jobs()
                if (j["state"] in S.ACTIVE or (j["state"] in (S.DRAFT_UPLOADED, S.AWAITING_USER)
                                               and j.get("next_at")))
                and (j.get("next_at") or 0) <= now]

    def next_wakeup(self):
        times = [j["next_at"] for j in self.jobs()
                 if j.get("next_at") and (j["state"] in S.ACTIVE
                                          or j["state"] in (S.DRAFT_UPLOADED, S.AWAITING_USER))]
        return min(times) if times else None

    def process(self):
        """Advance every due job by one step. One worker at a time."""
        if not self.running.acquire(blocking=False):
            return 0
        try:
            done = 0
            for job in self.due():
                self.step(job["id"])
                done += 1
            return done
        finally:
            self.running.release()

    def step(self, job_id):
        job = self.get(job_id)
        adapter = self.adapters.get(job["platform"])

        def update(**fields):
            def change(j):
                j.update(fields)
            fresh = self._mutate(job_id, change)
            job.update(fresh)

        def progress(state, detail, fraction=None):
            def change(j):
                j.update(state=state, detail=detail, progress=fraction)
            job.update(self._mutate(job_id, change))

        try:
            if adapter is None:
                raise PublishError(f"Unknown platform {job['platform']}.")
            result = adapter.run(job, update, progress) or {}
        except UnknownOutcome as exc:
            state = S.UNKNOWN_PUBLICATION if exc.state == S.UNKNOWN_PUBLICATION                 else S.NEEDS_ATTENTION
            return self._settle(job_id, state, str(exc), error=str(exc))
        except PublishError as exc:
            if exc.retryable:
                return self._backoff(job_id, exc)
            if committed(self.get(job_id)):
                return self._unknown(job_id, exc)
            state = S.FAILED if exc.state in (S.FAILED, "not_connected", "needs_configuration",
                                              "needs_approval", "not_eligible") else exc.state
            return self._settle(job_id, state, str(exc), error=str(exc),
                                error_kind=exc.state)
        except Exception as exc:            # noqa: BLE001 - one job must not stop the worker
            applog.error("publish.job", f"{job['platform']} job failed unexpectedly",
                         exc=exc, job=job_id)
            if committed(self.get(job_id)):
                return self._unknown(job_id, exc)
            return self._settle(job_id, S.FAILED, f"Unexpected error: {exc.__class__.__name__}",
                                error=f"Unexpected error ({exc.__class__.__name__}); see the log.")
        state = result.get("state", S.PROCESSING)
        check = result.get("check_after")

        def change(j):
            j.update(state=state, detail=result.get("detail") or j.get("detail"),
                     next_at=(self.clock() + check) if check else None,
                     error=None, progress=None)
            if state == S.PUBLISHED:
                j["result"] = {"post_id": result.get("post_id"), "url": result.get("url"),
                               "published_at": self.clock()}
                self._event(j, f"published: {result.get('url') or result.get('post_id') or ''}")
            elif state != j.get("_last_state"):
                self._event(j, S.JOB_LABELS.get(state, state))
            j["_last_state"] = state
        return self._mutate(job_id, change)

    def _settle(self, job_id, state, detail, **extra):
        def change(job):
            job.update(state=state, detail=detail, next_at=None, progress=None, **extra)
            self._event(job, f"{S.JOB_LABELS.get(state, state)}: {detail}")
        return self._mutate(job_id, change)

    def _unknown(self, job_id, exc):
        detail = ("The publish request was sent but Chopify could not confirm the result "
                  f"({exc.__class__.__name__}: {str(exc)[:200]}). Check the account: "
                  "\"Check again\" reads the post; nothing is posted again on its own.")
        return self._settle(job_id, S.UNKNOWN_PUBLICATION, detail, error=detail)

    def _backoff(self, job_id, exc):
        def change(job):
            job["attempts"] = job.get("attempts", 0) + 1
            if job["attempts"] > MAX_ATTEMPTS and committed(job):
                job.update(state=S.UNKNOWN_PUBLICATION, next_at=None, progress=None,
                           error=f"Could not confirm the result after {MAX_ATTEMPTS} attempts: "
                                 f"{exc}",
                           detail="The publish request was sent but the result could not be "
                                  "confirmed. Check the account, then \"Check again\".")
                self._event(job, "publication status unknown")
                return
            if job["attempts"] > MAX_ATTEMPTS:
                job.update(state=S.FAILED, error=str(exc), next_at=None,
                           detail=f"Gave up after {MAX_ATTEMPTS} attempts: {exc}")
                self._event(job, "gave up")
                return
            wait = exc.retry_after or min(BACKOFF_MAX, BACKOFF_BASE * 2 ** (job["attempts"] - 1))
            job.update(state=S.RATE_LIMITED if exc.state == "rate_limited" else job["state"]
                       if job["state"] in S.ACTIVE else S.READY,
                       error=str(exc), next_at=self.clock() + wait,
                       detail=f"{exc} Next try in {int(wait // 60) or 1} min.")
            self._event(job, f"retry in {int(wait)} s: {exc}")
        return self._mutate(job_id, change)

    # ------------------------------------------------------------ views
    def for_clip(self, project_id, clip_name):
        return [j for j in self.jobs() if j["project_id"] == project_id and j["clip"] == clip_name]

    def history(self, limit=200):
        return sorted(self.jobs(), key=lambda j: -(j.get("updated") or 0))[:limit]
