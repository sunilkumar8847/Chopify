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
  user confirms they checked the platform.
"""
import copy
import hashlib
import json
import secrets
import threading
import time
from pathlib import Path

import applog
from publishing import status as S
from publishing.base import PublishError, UnknownOutcome

MAX_ATTEMPTS = 6
BACKOFF_BASE = 30
BACKOFF_MAX = 3600
HISTORY_KEEP = 2000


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
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _save(self, jobs):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + f".{secrets.token_hex(4)}.tmp")
        temp.write_text(json.dumps(jobs[-HISTORY_KEEP:], indent=1), encoding="utf-8")
        temp.replace(self.path)

    def get(self, job_id):
        for job in self.jobs():
            if job["id"] == job_id:
                return job
        raise KeyError("Publishing job not found.")

    def _mutate(self, job_id, change):
        with self.lock:
            jobs = self.jobs()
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
            jobs = self.jobs()
            for job in jobs:
                if job.get("key") == key and job["state"] not in (S.FAILED, S.CANCELLED):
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
            if job["state"] not in (S.FAILED, S.RATE_LIMITED, S.NEEDS_ATTENTION):
                raise ValueError("Only failed, rate-limited or attention jobs can be retried.")
            if job["state"] == S.NEEDS_ATTENTION:
                for key in ("post_sent", "publish_sent"):
                    job["remote"].pop(key, None)
            job.update(state=S.READY, error=None, attempts=0, next_at=self.clock(),
                       detail="Queued again")
            self._event(job, "retried by you" + (" after checking" if confirm_checked else ""))
        return self._mutate(job_id, change)

    def cancel(self, job_id):
        def change(job):
            if job["state"] not in (S.READY, S.RATE_LIMITED, S.FAILED, S.NEEDS_ATTENTION):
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
            return self._settle(job_id, S.NEEDS_ATTENTION, str(exc), error=str(exc))
        except PublishError as exc:
            if exc.retryable:
                return self._backoff(job_id, exc)
            state = S.FAILED if exc.state in (S.FAILED, "not_connected", "needs_configuration",
                                              "needs_approval", "not_eligible") else exc.state
            return self._settle(job_id, state, str(exc), error=str(exc),
                                error_kind=exc.state)
        except Exception as exc:            # noqa: BLE001 - one job must not stop the worker
            applog.error("publish.job", f"{job['platform']} job failed unexpectedly",
                         exc=exc, job=job_id)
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

    def _backoff(self, job_id, exc):
        def change(job):
            job["attempts"] = job.get("attempts", 0) + 1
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
