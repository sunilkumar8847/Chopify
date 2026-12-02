"""Publishing as Studio uses it: connections, settings, OAuth, jobs, worker."""
import threading
import time
from pathlib import Path

import applog
import projects
from publishing import oauth
from publishing import status as S
from publishing.base import NeedsConfiguration, PublishError
from publishing.credentials import Vault
from publishing.instagram import Instagram
from publishing.media_host import MediaHost
from publishing.queue import PublishQueue, file_sha256
from publishing.tiktok import TikTok
from publishing.x import X
from publishing.youtube import YouTube

ORDER = ("youtube", "instagram", "tiktok", "x")
# What a user may configure per platform (secrets are write-only).
APP_FIELDS = {
    "instagram": ("app_id", "app_secret"),
    "tiktok": ("client_key", "client_secret", "direct_post_audited"),
    "x": ("client_id", "client_secret", "costs_acknowledged"),
}
SETUP = {
    "youtube": "docs/YOUTUBE.md",
    "instagram": "docs/PUBLISHING.md#instagram",
    "tiktok": "docs/PUBLISHING.md#tiktok",
    "x": "docs/PUBLISHING.md#x",
}


class Publisher:
    def __init__(self, root, youtube_account, uploads, kick_uploads=None, directory=None,
                 http=None, clock=time.time):
        self.root = Path(root)
        self.vault = Vault(directory)
        self.host = MediaHost(self.vault, clock=clock, http=http)
        self.flows = oauth.Flows(clock)
        self.adapters = {
            "youtube": YouTube(youtube_account, uploads, kick_uploads),
            "instagram": Instagram(self.vault, self.host, http=http, clock=clock),
            "tiktok": TikTok(self.vault, http=http, clock=clock),
            "x": X(self.vault, http=http, clock=clock),
        }
        self.queue = PublishQueue(self.vault.dir, self.adapters, clock=clock)
        self.clock = clock
        self.port = None
        self.timer = None
        self.closing = False
        self.wake = threading.Event()

    # ------------------------------------------------------------ overview
    def redirect(self, platform):
        if not self.port:
            raise NeedsConfiguration("Studio's address is not known yet.")
        return f"http://127.0.0.1:{self.port}/oauth/{platform}/callback"

    def connections(self):
        out = {}
        for platform in ORDER:
            try:
                info = self.adapters[platform].connection()
            except Exception as exc:            # noqa: BLE001 - shown, never fatal
                info = {"platform": platform, "state": S.NEEDS_CONFIGURATION,
                        "label": S.CONNECTION_LABELS[S.NEEDS_CONFIGURATION],
                        "reason": f"Could not read the connection ({exc.__class__.__name__}).",
                        "can_publish": False}
            if platform in APP_FIELDS:
                info["app"] = self.vault.public(platform, "app")
                try:
                    info["redirect_uri"] = self.redirect(platform)
                except NeedsConfiguration:
                    info["redirect_uri"] = None
            info["setup"] = SETUP[platform]
            out[platform] = info
        return out

    def overview(self):
        return {"connections": self.connections(), "hosting": self.host.status(),
                "labels": {"connection": S.CONNECTION_LABELS, "job": S.JOB_LABELS},
                "jobs": [self.public_job(j) for j in self.queue.history(100)]}

    @staticmethod
    def public_job(job):
        return {k: v for k, v in job.items() if k not in ("key", "_last_state")}

    # ------------------------------------------------------------ settings
    def configure(self, platform, values):
        if platform == "media_host":
            self.host.configure(values or {})
            return self.host.status()
        if platform not in APP_FIELDS:
            raise ValueError("Unknown platform.")
        clean = {}
        for key in APP_FIELDS[platform]:
            if key in (values or {}):
                value = values[key]
                if key in ("direct_post_audited", "costs_acknowledged"):
                    clean[key] = value is True
                else:
                    value = str(value or "").strip()
                    if any(c.isspace() for c in value):
                        raise ValueError(f"{key} must not contain spaces.")
                    clean[key] = value
        self.vault.update(platform, "app", clean)
        return self.connections()[platform]

    def remove_app(self, platform):
        if platform == "media_host":
            self.host.remove()
        elif platform in APP_FIELDS:
            self.vault.delete(platform, "app")
        else:
            raise ValueError("Unknown platform.")
        return self.overview()

    # ------------------------------------------------------------ OAuth
    def connect(self, platform):
        adapter = self.adapters.get(platform)
        if platform not in APP_FIELDS or adapter is None:
            raise ValueError("Connect YouTube in Settings → YouTube account.")
        redirect = self.redirect(platform)
        verifier, challenge = oauth.pkce_pair()
        state = self.flows.start(platform, verifier=verifier, redirect=redirect)
        if platform == "instagram":
            return adapter.authorize_url(redirect, state)
        return adapter.authorize_url(redirect, state, (verifier, challenge))

    def finish(self, platform, state, code=None, error=None):
        flow = self.flows.finish(platform, state)            # CSRF: state checked first
        if error:
            raise PublishError(f"The sign-in was cancelled or refused ({error}).")
        if not code:
            raise PublishError("The sign-in returned no authorization code.")
        result = self.adapters[platform].finish(code, flow["redirect"],
                                                verifier=flow["verifier"])
        applog.info("publish.connect", f"{platform} account connected")
        return result

    def use_token(self, platform, token):
        if platform != "instagram":
            raise ValueError("Pasting a token is only supported for Instagram.")
        return self.adapters["instagram"].use_token(token)

    def disconnect(self, platform):
        result = self.adapters[platform].disconnect()
        applog.info("publish.disconnect", f"{platform} account disconnected",
                    revoked=result.get("revoked"))
        return result

    # ------------------------------------------------------------ publish
    def clip(self, project_id, clip_name):
        import share
        path, clip = share.clip_file(self.root, project_id, clip_name)
        details = share._clip_details(clip)
        return path, clip, details

    def preflight(self, project_id, clip_name, destinations):
        """Per destination: [] when ready, else the problems. Uploads nothing."""
        _, clip, details = self.clip(project_id, clip_name)
        out = {}
        for item in destinations:
            platform = item.get("platform")
            if platform not in self.adapters:
                out[str(platform)] = ["Unknown destination."]
                continue
            adapter = self.adapters[platform]
            info = adapter.connection()
            problems = [] if info.get("can_publish") else [
                f"{info.get('label')}: {info.get('reason')}"]
            if not problems:
                try:
                    problems = adapter.preflight(details, item.get("options") or {})
                except PublishError as exc:
                    problems = [str(exc)]
            out[platform] = problems
        return out

    def publish(self, project_id, clip_name, destinations, confirm=False):
        """Queue the confirmed destinations; each is independent."""
        if confirm is not True:
            raise ValueError("Publishing needs your explicit confirmation.")
        if not isinstance(destinations, list) or not destinations:
            raise ValueError("Choose at least one destination.")
        _, clip, _ = self.clip(project_id, clip_name)
        checks = self.preflight(project_id, clip_name, destinations)
        sha = file_sha256(clip)
        results = {}
        for item in destinations:
            platform = item.get("platform")
            if checks.get(platform):
                results[platform] = {"queued": False, "problems": checks[platform]}
                continue
            account = (self.adapters[platform].connection().get("account") or {})
            job = self.queue.submit(platform, project_id, clip.name, clip, account,
                                    item.get("options") or {}, sha256=sha)
            results[platform] = {"queued": not job.get("duplicate"),
                                 "duplicate": bool(job.get("duplicate")),
                                 "job": self.public_job(job)}
        applog.info("publish.request", "Publishing requested in Studio", project_id=project_id,
                    platforms=[d.get("platform") for d in destinations],
                    queued=[p for p, r in results.items() if r.get("queued")])
        self.kick()
        return {"clip": clip.name, "results": results}

    def jobs_for(self, project_id, clip_name):
        return [self.public_job(j) for j in self.queue.for_clip(project_id, clip_name)]

    def retry(self, job_id, confirm_checked=False):
        job = self.queue.retry(job_id, confirm_checked=confirm_checked)
        if job["platform"] == "youtube" and job["remote"].get("upload_id"):
            uploads = self.adapters["youtube"].uploads
            entry = uploads.get(job["remote"]["upload_id"])
            if entry["state"] in ("failed", "quota_wait"):
                uploads.retry(entry["id"])
            elif entry["state"] == "cancelled":
                self.queue._mutate(job_id, lambda j: j["remote"].pop("upload_id", None))
        self.kick()
        return self.public_job(job)

    def cancel(self, job_id):
        job = self.queue.get(job_id)
        if job["platform"] == "youtube" and job["remote"].get("upload_id"):
            self.adapters["youtube"].uploads.cancel(job["remote"]["upload_id"])
        return self.public_job(self.queue.cancel(job_id))

    # ------------------------------------------------------------ worker
    def start(self, port):
        self.port = port
        threading.Thread(target=self._loop, name="chopify-publish", daemon=True).start()

    def kick(self):
        self.wake.set()

    def stop(self):
        self.closing = True
        self.wake.set()

    def _loop(self):
        swept = 0.0
        while not self.closing:
            try:
                self.queue.process()
                if self.clock() - swept > 3600:
                    active = {j["id"] for j in self.queue.jobs() if j["state"] in S.ACTIVE}
                    self.host.sweep(active)
                    swept = self.clock()
            except Exception as exc:            # noqa: BLE001 - the worker keeps running
                applog.error("publish.worker", "Publishing worker error", exc=exc)
            wake = self.queue.next_wakeup()
            delay = 30.0 if wake is None else max(1.0, min(30.0, wake - self.clock()))
            self.wake.wait(delay)
            self.wake.clear()
