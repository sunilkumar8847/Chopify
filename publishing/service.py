"""Publishing as Studio uses it: connections, settings, OAuth, jobs, worker."""
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import applog
import projects
from publishing import oauth
from publishing import status as S
from publishing.base import NeedsConfiguration, PublishError
from publishing.credentials import Vault
from publishing.instagram import Instagram
from publishing.media_host import MediaHost
from publishing.queue import PublishQueue, file_sha256
from publishing.rizamo import (PROVIDER as RIZAMO, TIKTOK_MANUAL, Rizamo, RizamoChannel,
                               Route)
from publishing.tiktok import TikTok
from publishing.x import X
from publishing.youtube import YouTube

ORDER = ("youtube", "instagram", "tiktok", "x")
# What a user may configure per platform (secrets are write-only).
APP_FIELDS = {
    # login_method: "unified" (Instagram API with Unified Login, Meta's setup for
    # new apps) or "instagram" (Instagram API with Instagram Login, legacy).
    "instagram": ("login_method", "app_id", "app_secret", "config_id", "redirect_url"),
    "tiktok": ("client_key", "client_secret", "direct_post_audited"),
    "x": ("client_id", "client_secret", "costs_acknowledged"),
}
# Publishing routes. Defaults: Instagram through Rizamo's free plan, TikTok and
# X as manual exports only, YouTube native. TikTok is never published through
# Rizamo; its native inbox-draft upload stays disabled (TIKTOK_NATIVE_ENABLED)
# until TikTok's authorization and intended-use requirements are shown to be met.
ROUTE_CHOICES = {"instagram": ("rizamo", "native"), "tiktok": ("manual", "native"),
                 "x": ("manual", "native")}
DEFAULT_ROUTES = {"instagram": "rizamo", "tiktok": "manual", "x": "manual", "zero_cost": True}
TIKTOK_NATIVE_ENABLED = False
# A review is valid this long, once; options only the server may set.
REVIEW_SECONDS = 15 * 60
SERVER_OPTIONS = ("provider", "locked_account_id")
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
        self.native = {
            "instagram": Instagram(self.vault, self.host, http=http, clock=clock),
            "tiktok": TikTok(self.vault, http=http, clock=clock),
            "x": X(self.vault, http=http, clock=clock),
        }
        self.rizamo = Rizamo(self.vault, http=http, clock=clock)
        self.tiktok_native_enabled = TIKTOK_NATIVE_ENABLED
        self.reviews = {}
        self.lock = threading.RLock()
        # Each platform goes through its route; a job keeps the provider it was
        # queued with. Native-only actions (sign-in, tokens) reach the native adapter.
        self.adapters = {
            "youtube": YouTube(youtube_account, uploads, kick_uploads),
            "instagram": Route("instagram", self.native["instagram"],
                               RizamoChannel(self.rizamo, "instagram"), self.routes),
            "tiktok": Route("tiktok", self.native["tiktok"], None, self.routes,
                            manual_reason=TIKTOK_MANUAL,
                            native_allowed=lambda: self.tiktok_native_enabled),
            "x": Route("x", self.native["x"], None, self.routes),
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

    def _redirect_for(self, platform):
        try:
            loopback = self.redirect(platform)
        except NeedsConfiguration:
            loopback = None
        if platform == "instagram":
            return self.adapters["instagram"].redirect_uri(loopback)
        return loopback

    def routes(self):
        """The current route per platform (zero-cost mode forces X to manual)."""
        saved = self.vault.read("routing", "app")
        routes = {**DEFAULT_ROUTES, **{k: v for k, v in saved.items()
                                       if k in DEFAULT_ROUTES}}
        for platform, choices in ROUTE_CHOICES.items():
            if routes[platform] not in choices:
                routes[platform] = DEFAULT_ROUTES[platform]
        if routes["zero_cost"] is not False:
            routes["zero_cost"] = True
            routes["x"] = "manual"
        if not self.tiktok_native_enabled:
            routes["tiktok"] = "manual"
        return routes

    def set_routes(self, values):
        clean = {}
        for key, value in (values or {}).items():
            if key == "zero_cost":
                clean[key] = value is not False
            elif key in ROUTE_CHOICES:
                if key == "tiktok" and value == RIZAMO:
                    raise ValueError(TIKTOK_MANUAL)
                if key == "tiktok" and value == "native" and not self.tiktok_native_enabled:
                    raise ValueError("TikTok's draft upload through your own TikTok app is "
                                     "disabled in this version of Chopify. " + TIKTOK_MANUAL)
                if value not in ROUTE_CHOICES[key]:
                    raise ValueError(f"Unknown route for {key}.")
                clean[key] = value
        if clean.get("x") == "native" and clean.get("zero_cost", self.routes()["zero_cost"]):
            raise ValueError("X publishing costs API credits: turn zero-cost mode off first.")
        self.vault.update("routing", "app", clean)
        return self.routes()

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
                info["redirect_uri"] = self._redirect_for(platform)
                info["route"] = self.routes()[platform]
                # Settings shows the native app connection even when another
                # route is used for publishing.
                try:
                    native = self.native[platform].connection()
                except Exception as exc:        # noqa: BLE001 - shown, never fatal
                    native = {"platform": platform, "state": S.NEEDS_CONFIGURATION,
                              "label": S.CONNECTION_LABELS[S.NEEDS_CONFIGURATION],
                              "reason": f"Could not read the connection "
                                        f"({exc.__class__.__name__}).", "can_publish": False}
                info["native"] = {**native, "app": info["app"],
                                  "redirect_uri": info["redirect_uri"],
                                  "setup": SETUP[platform]}
            info["setup"] = SETUP[platform]
            out[platform] = info
        return out

    def overview(self):
        return {"connections": self.connections(), "hosting": self.host.status(),
                "rizamo": self.rizamo.status(), "routes": self.routes(),
                "route_rules": {"tiktok_native": self.tiktok_native_enabled},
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
        if platform == RIZAMO:
            return self.rizamo.configure(values or {})
        if platform == "routing":
            return self.set_routes(values or {})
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
        if platform == "instagram":
            Instagram.check_app(clean)
        self.vault.update(platform, "app", clean)
        return self.connections()[platform]

    def remove_app(self, platform):
        if platform == "media_host":
            self.host.remove()
        elif platform == RIZAMO:
            # Forgets the key on this computer only; nothing changes in Rizamo.
            self.vault.delete(RIZAMO, "app")
            self.vault.delete(RIZAMO, "state")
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
        if platform == "instagram":
            redirect = adapter.redirect_uri(redirect)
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

    def finish_redirect(self, platform, address):
        """Finish a sign-in whose redirect went to an HTTPS page outside Studio
        (Instagram Unified Login): the user pastes the address it landed on.
        The same single-use state check applies."""
        if platform != "instagram":
            raise ValueError("Only Instagram Unified Login finishes from a pasted address.")
        parts = urlsplit(str(address or "").strip())
        if parts.scheme != "https" or not parts.netloc:
            raise ValueError("Paste the whole address (https://...) of the page Meta sent "
                             "you to after signing in.")
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        return self.finish(platform, query.get("state"), query.get("code"),
                           query.get("error_reason") or query.get("error"))

    def select_account(self, platform, account_id):
        if platform != "instagram":
            raise ValueError("Only Instagram can choose between shared accounts.")
        return self.adapters["instagram"].select_account(account_id)

    # ------------------------------------------------------------ Rizamo
    def rizamo_connect(self, network):
        result = self.rizamo.connect_link(network)
        applog.info("publish.rizamo", f"Rizamo connect link created for {network}")
        return result

    def rizamo_refresh(self):
        return self.rizamo.refresh()

    def rizamo_remove(self, account_id):
        result = self.rizamo.remove_account(str(account_id or ""))
        applog.info("publish.rizamo", "Rizamo account removed")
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

    # ------------------------------------------------------------ review
    @staticmethod
    def _clean_options(item):
        options = dict((item or {}).get("options") or {})
        for key in SERVER_OPTIONS:
            options.pop(key, None)              # only the server sets these
        return options

    def review(self, project_id, clip_name, destinations):
        """The server's record of what the review dialog shows: for each
        destination the platform, the account (read here, never from the
        browser) and the options, plus the clip and its SHA-256. Publishing
        later must present its token and match it exactly."""
        if not isinstance(destinations, list) or not destinations:
            raise ValueError("Choose at least one destination.")
        _, clip, _ = self.clip(project_id, clip_name)
        checks = self.preflight(project_id, clip_name, destinations)
        items, accounts = [], {}
        for item in destinations:
            platform = item.get("platform")
            if platform not in self.adapters or platform in accounts:
                raise ValueError("Unknown or repeated destination.")
            account = dict(self.adapters[platform].connection().get("account") or {})
            accounts[platform] = account
            items.append({"platform": platform, "options": self._clean_options(item),
                          "account": account})
        now = self.clock()
        with self.lock:
            self.reviews = {t: r for t, r in self.reviews.items() if r["expires"] > now}
            token = secrets.token_urlsafe(24)
            self.reviews[token] = {"project_id": project_id, "clip": clip.name,
                                   "sha256": file_sha256(clip), "destinations": items,
                                   "created": now, "expires": now + REVIEW_SECONDS}
        return {"review_token": token, "expires_at": now + REVIEW_SECONDS,
                "checks": checks, "accounts": accounts}

    def _take_review(self, token, project_id, clip, destinations):
        """The review record for this request (single use), or ValueError."""
        with self.lock:
            record = self.reviews.pop(str(token or ""), None)
        if not record:
            raise ValueError("This review is no longer valid (already used, or Studio "
                             "restarted). Nothing was sent: review the post again.")
        if record["expires"] <= self.clock():
            raise ValueError("This review expired. Nothing was sent: review the post again.")
        if record["project_id"] != project_id or record["clip"] != clip.name:
            raise ValueError("The clip is not the one you reviewed. Nothing was sent.")
        if file_sha256(clip) != record["sha256"]:
            raise ValueError("The clip's file changed since you reviewed it. Nothing was "
                             "sent: review it again.")
        reviewed = {d["platform"]: d for d in record["destinations"]}
        chosen = []
        for item in destinations:
            platform = (item or {}).get("platform")
            if platform not in reviewed or \
                    self._clean_options(item) != reviewed[platform]["options"]:
                raise ValueError("A destination or its settings changed since the review. "
                                 "Nothing was sent: review the post again.")
            chosen.append(reviewed[platform])
        return chosen

    def publish(self, project_id, clip_name, destinations, confirm=False, review_token=None):
        """Queue the confirmed destinations; each is independent. With a review
        token the destinations, accounts, options and clip are the reviewed
        ones; Rizamo destinations always need one."""
        if confirm is not True:
            raise ValueError("Publishing needs your explicit confirmation.")
        if not isinstance(destinations, list) or not destinations:
            raise ValueError("Choose at least one destination.")
        _, clip, _ = self.clip(project_id, clip_name)
        reviewed = None
        if review_token is not None:
            reviewed = {d["platform"]: d for d in
                        self._take_review(review_token, project_id, clip, destinations)}
        checks = self.preflight(project_id, clip_name, destinations)
        sha = file_sha256(clip)
        results = {}
        for item in destinations:
            platform = item.get("platform")
            if checks.get(platform):
                results[platform] = {"queued": False, "problems": checks[platform]}
                continue
            account = (self.adapters[platform].connection().get("account") or {})
            options = reviewed[platform]["options"] if reviewed else self._clean_options(item)
            options = dict(options)
            if platform in ROUTE_CHOICES:
                # Set by the server, never by the browser: the job keeps this route.
                route = self.routes()[platform]
                options["provider"] = RIZAMO if route == RIZAMO else "native"
                if route == RIZAMO:
                    # Lock the account from the server's review record; Rizamo's
                    # account now must still be that one.
                    if not reviewed:
                        results[platform] = {"queued": False, "problems": [
                            "Review the post before publishing. Nothing was sent."]}
                        continue
                    locked = str((reviewed[platform]["account"] or {}).get("id") or "")
                    if not locked or str(account.get("id") or "") != locked:
                        results[platform] = {"queued": False, "problems": [
                            "The account changed since you reviewed this post. Nothing was "
                            "sent: review it again."]}
                        continue
                    options["locked_account_id"] = locked
                    account = reviewed[platform]["account"]
            job = self.queue.submit(platform, project_id, clip.name, clip, account,
                                    options, sha256=sha)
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
        job = self.queue.get(job_id)
        upload_id = job["platform"] == "youtube" and job["remote"].get("upload_id")
        youtube = self.adapters["youtube"]
        state = youtube.uploads.get(upload_id)["state"] if upload_id else None
        if state in ("cancelled", "draft"):        # withdrawn: this job approves it again
            job = self.queue.retry(job_id, confirm_checked=confirm_checked)
            self.queue._mutate(job_id, lambda j: j["remote"].pop("upload_id") and None)
        elif upload_id:
            # The upload queue owns the video and its session; the job follows it.
            if state != "uploaded":
                youtube.uploads.retry(upload_id, confirm_absent=confirm_checked)
            job = self.queue.follow(job_id, "retried by you")
            youtube.kick()
        else:
            job = self.queue.retry(job_id, confirm_checked=confirm_checked)
        self.kick()
        return self.public_job(job)

    def follow_upload(self, upload_id):
        """An upload was retried or linked from its own page: its job reads it again."""
        for job in self.queue.jobs():
            if job["remote"].get("upload_id") == upload_id and job["state"] != S.PUBLISHED:
                self.queue.follow(job["id"], "upload retried by you")
        self.kick()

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
