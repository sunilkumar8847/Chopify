"""Instagram Reels through the Instagram API with Instagram Login
(https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/).

Flow (content publishing):
1. the clip is uploaded to your media hosting (``media_host``) and Meta gets a
   time-limited HTTPS link ("the media must be hosted on a publicly accessible
   server"),
2. ``POST /{ig-user-id}/media`` (media_type=REELS) creates a container,
3. ``GET /{container}?fields=status_code`` until FINISHED,
4. ``POST /{ig-user-id}/media_publish`` (creation_id) publishes; the returned
   media ID is the post, its ``permalink`` the URL,
5. the hosted copy is deleted.

Only Instagram professional accounts (Business or Creator) can publish.
Accounts without a role on your Meta app need Advanced Access (App Review and
Business Verification). Publishing is limited per account per 24 hours
(``content_publishing_limit``); Chopify checks it before publishing.
"""
import time
from urllib.parse import urlencode

from publishing import status as S
from publishing import transport
from publishing.base import (Adapter, NeedsConfiguration, NotConnected, NotEligible,
                             PublishError, RateLimited, TokenExpired, Transient,
                             UnknownOutcome, body_json)

PLATFORM = "instagram"
VERSION = "v27.0"
AUTHORIZE = "https://www.instagram.com/oauth/authorize"
TOKEN = "https://api.instagram.com/oauth/access_token"
GRAPH = "https://graph.instagram.com"
SCOPES = ("instagram_business_basic", "instagram_business_content_publish")
ELIGIBLE = {"BUSINESS", "MEDIA_CREATOR", "CREATOR"}
LONG_LIVED = 60 * 86400
REFRESH_AFTER = 86400              # a long-lived token can be refreshed after 24 h
REFRESH_WHEN_LEFT = 20 * 86400
# Reels specs (IG User Media reference)
MAX_BYTES = 300 * 1024 * 1024
MIN_SECONDS, MAX_SECONDS = 3, 15 * 60
CAPTION_MAX, HASHTAGS_MAX, MENTIONS_MAX = 2200, 30, 20
POLL_SECONDS = 60                  # "querying a container's status once per minute"
POLL_LIMIT_SECONDS = 30 * 60
RATE_CODES = {4, 17, 32, 613}


def _error(data, status):
    err = data.get("error") or {}
    return err, f"{err.get('message') or 'HTTP ' + str(status)}"


class Instagram(Adapter):
    platform = PLATFORM
    name = "Instagram"
    mode = "direct"

    def __init__(self, vault, host, http=None, clock=time.time):
        self.vault, self.host, self.http, self.clock = vault, host, http, clock

    # ------------------------------------------------------------- HTTP
    def _call(self, method, url, params=None, form=None, token=None):
        query = dict(params or {})
        if token:
            query["access_token"] = token
        full = url + ("?" + urlencode(query) if query else "")
        body = urlencode(form).encode() if form is not None else None
        headers = {"Content-Type": "application/x-www-form-urlencoded"} if form is not None else {}
        status, _, raw = transport.request(method, full, headers, body, transport=self.http)
        data = body_json(raw)
        if status >= 400 or "error" in data:
            err, message = _error(data, status)
            message = transport.redact(message, token)
            if err.get("code") == 190 or status == 401:
                raise TokenExpired("Instagram access expired or was revoked. Connect "
                                   "the account again.")
            if err.get("code") in RATE_CODES or status == 429:
                raise RateLimited(f"Instagram rate limit: {message}", retry_after=3600)
            if status >= 500 or err.get("is_transient"):
                raise Transient(f"Instagram is temporarily unavailable: {message}")
            raise PublishError(f"Instagram refused the request: {message}")
        return data

    # ------------------------------------------------------------- account
    def app(self):
        return self.vault.read(PLATFORM, "app")

    def token(self):
        return self.vault.read(PLATFORM, "token")

    def authorize_url(self, redirect, state):
        app = self.app()
        if not app.get("app_id"):
            raise NeedsConfiguration("Add your Instagram App ID and App secret first.")
        return AUTHORIZE + "?" + urlencode({
            "client_id": app["app_id"], "redirect_uri": redirect, "response_type": "code",
            "scope": ",".join(SCOPES), "state": state})

    def finish(self, code, redirect, **_):
        app = self.app()
        if not app.get("app_id") or not app.get("app_secret"):
            raise NeedsConfiguration("Add your Instagram App ID and App secret first.")
        data = self._call("POST", TOKEN, form={
            "client_id": app["app_id"], "client_secret": app["app_secret"],
            "grant_type": "authorization_code", "redirect_uri": redirect, "code": code})
        first = (data.get("data") or [data])[0]
        short = first.get("access_token")
        if not short:
            raise PublishError("Instagram did not return an access token.")
        granted = first.get("permissions") or []
        if isinstance(granted, str):
            granted = granted.split(",")
        long = self._call("GET", f"{GRAPH}/access_token", {
            "grant_type": "ig_exchange_token", "client_secret": app["app_secret"]}, token=short)
        return self._save_token(long["access_token"], int(long.get("expires_in") or LONG_LIVED),
                                granted)

    def use_token(self, access_token):
        """A long-lived token generated in the Meta App Dashboard (Instagram >
        API setup with Instagram business login > Generate token)."""
        access_token = str(access_token or "").strip()
        if len(access_token) < 20 or any(c.isspace() for c in access_token):
            raise ValueError("Paste the whole access token from the Meta App Dashboard.")
        return self._save_token(access_token, LONG_LIVED, None)

    def _save_token(self, access_token, expires_in, granted):
        me = self._call("GET", f"{GRAPH}/{VERSION}/me",
                        {"fields": "user_id,username,account_type"}, token=access_token)
        me = (me.get("data") or [me])[0] if "data" in me else me
        account_type = str(me.get("account_type") or "").upper()
        token = {"access_token": access_token, "issued_at": self.clock(),
                 "expires_at": self.clock() + expires_in,
                 "user_id": str(me.get("user_id") or me.get("id") or ""),
                 "username": me.get("username"), "account_type": account_type,
                 "permissions": granted}
        if account_type and account_type not in ELIGIBLE:
            raise NotEligible("This Instagram account is not a professional (Business or "
                              "Creator) account. Switch it in the Instagram app, then connect.")
        self.vault.write(PLATFORM, "token", token)
        return {"username": token["username"], "account_type": account_type}

    def access_token(self):
        token = self.token()
        if not token.get("access_token"):
            raise NotConnected("Connect an Instagram professional account first.")
        if token.get("expires_at", 0) <= self.clock():
            raise TokenExpired("The Instagram access token expired (60 days). Connect again.")
        left = token["expires_at"] - self.clock()
        if left < REFRESH_WHEN_LEFT and self.clock() - token.get("issued_at", 0) > REFRESH_AFTER:
            try:
                new = self._call("GET", f"{GRAPH}/refresh_access_token",
                                 {"grant_type": "ig_refresh_token"}, token=token["access_token"])
                token.update(access_token=new["access_token"], issued_at=self.clock(),
                             expires_at=self.clock() + int(new.get("expires_in") or LONG_LIVED))
                self.vault.write(PLATFORM, "token", token)
            except Transient:
                pass                                   # the current token still works
        return token["access_token"]

    def connection(self):
        app, token = self.app(), self.token()
        info = {"platform": PLATFORM, "name": self.name, "mode": self.mode,
                "account": None, "reason": "", "can_publish": False,
                "requires": ["Instagram professional account (Business or Creator)",
                             "Meta app with Instagram API (Instagram Login)",
                             "Media hosting (S3-compatible, HTTPS)"],
                "app_configured": bool(app.get("app_id") and app.get("app_secret"))}
        if token.get("access_token"):
            info["account"] = {"id": token.get("user_id"), "name": token.get("username"),
                               "type": token.get("account_type")}
            if token.get("expires_at", 0) <= self.clock():
                info.update(state=S.NOT_CONNECTED, reason="The access token expired. "
                            "Connect again.")
            elif not self.host.configured():
                info.update(state=S.NEEDS_CONFIGURATION, reason="Configure media hosting: "
                            "Instagram fetches the video from an HTTPS link.")
            else:
                info.update(state=S.CONNECTED, can_publish=True,
                            reason="Publishes Reels directly.")
        elif not info["app_configured"]:
            info.update(state=S.NEEDS_CONFIGURATION, reason="Add your Meta app's Instagram "
                        "App ID and secret, or paste a token from the App Dashboard.")
        else:
            info.update(state=S.NOT_CONNECTED, reason="Connect your Instagram account.")
        info["label"] = S.CONNECTION_LABELS[info["state"]]
        return info

    def disconnect(self):
        # Instagram Login has no token revocation endpoint for this flow; the
        # user removes the app in Instagram (Settings > Apps and websites).
        self.vault.delete(PLATFORM, "token")
        return {"disconnected": True, "revoked": False,
                "note": "Also remove the app in Instagram: Settings > Apps and websites."}

    # ------------------------------------------------------------- publishing
    def preflight(self, clip, options):
        import share
        problems = []
        if clip["bytes"] > MAX_BYTES:
            problems.append(f"Video is {clip['bytes'] // 2**20} MB; Reels allow 300 MB.")
        seconds = clip.get("duration")
        if seconds and not MIN_SECONDS <= seconds <= MAX_SECONDS:
            problems.append(f"Video is {seconds:.0f} s; Reels need 3 s to 15 min.")
        caption = options.get("caption") or ""
        if share.utf16_length(caption) > CAPTION_MAX:
            problems.append(f"Caption is longer than {CAPTION_MAX} characters.")
        if len(share.hashtags_in(caption)) > HASHTAGS_MAX:
            problems.append(f"More than {HASHTAGS_MAX} hashtags.")
        if len(share.mentions_in(caption)) > MENTIONS_MAX:
            problems.append(f"More than {MENTIONS_MAX} @mentions.")
        return problems

    def run(self, job, update, progress):
        token = self.access_token()
        account = self.token()["user_id"]
        remote = job.setdefault("remote", {})
        options = job.get("options") or {}
        if not remote.get("container_id"):
            if not remote.get("hosted_url") or remote.get("hosted_expires", 0) < self.clock() + 600:
                progress(S.UPLOADING, "Uploading the clip to your media hosting")
                hosted = self.host.upload(job["file"], job["id"])
                update(remote={**remote, "hosted_key": hosted["key"],
                               "hosted_url": hosted["url"],
                               "hosted_expires": hosted["expires_at"]})
                remote = job["remote"]
            progress(S.UPLOADING, "Creating the Instagram Reel")
            form = {"media_type": "REELS", "video_url": remote["hosted_url"],
                    "caption": options.get("caption") or "",
                    "share_to_feed": "true" if options.get("share_to_feed", True) else "false"}
            if options.get("thumb_offset_ms") is not None:
                form["thumb_offset"] = str(int(options["thumb_offset_ms"]))
            data = self._call("POST", f"{GRAPH}/{VERSION}/{account}/media", form=form,
                              token=token)
            update(remote={**remote, "container_id": data["id"],
                           "container_created": self.clock()})
            remote = job["remote"]
            return {"state": S.PROCESSING, "check_after": 15,
                    "detail": "Instagram is processing the video"}
        container = remote["container_id"]
        info = self._call("GET", f"{GRAPH}/{VERSION}/{container}",
                          {"fields": "status_code,status"}, token=token)
        code = info.get("status_code")
        if code == "PUBLISHED":
            # media_publish went through earlier but its answer was lost
            self._cleanup(remote)
            return {"state": S.PUBLISHED, "post_id": remote.get("media_id"),
                    "url": remote.get("permalink"),
                    "detail": "Instagram reports the Reel as published."}
        if code in ("ERROR", "EXPIRED"):
            self._cleanup(remote)
            raise PublishError(f"Instagram could not process the video ({code}"
                               f"{': ' + str(info.get('status')) if info.get('status') else ''}).")
        if code != "FINISHED":
            if self.clock() - remote.get("container_created", self.clock()) > POLL_LIMIT_SECONDS:
                self._cleanup(remote)
                raise PublishError("Instagram did not finish processing within 30 minutes.")
            return {"state": S.PROCESSING, "check_after": POLL_SECONDS,
                    "detail": "Instagram is processing the video"}
        limit = self._call("GET", f"{GRAPH}/{VERSION}/{account}/content_publishing_limit",
                           {"fields": "quota_usage,config"}, token=token)
        row = (limit.get("data") or [{}])[0]
        total = (row.get("config") or {}).get("quota_total")
        if total is not None and row.get("quota_usage", 0) >= total:
            raise RateLimited(f"This Instagram account reached its limit of {total} "
                              "API-published posts in 24 hours.", retry_after=3600)
        progress(S.PROCESSING, "Publishing the Reel")
        update(remote={**remote, "publish_sent": self.clock()})
        try:
            data = self._call("POST", f"{GRAPH}/{VERSION}/{account}/media_publish",
                              form={"creation_id": container}, token=token)
        except Transient as exc:
            # The next run asks the container: PUBLISHED or still FINISHED.
            raise Transient(f"{exc} Chopify will check the container before trying again.")
        media_id = data.get("id")
        if not media_id:
            raise UnknownOutcome("Instagram did not return a media ID. Check the account "
                                 "before publishing again.")
        update(remote={**job["remote"], "media_id": media_id})
        permalink = None
        try:
            permalink = self._call("GET", f"{GRAPH}/{VERSION}/{media_id}",
                                   {"fields": "permalink"}, token=token).get("permalink")
        except PublishError:
            pass
        self._cleanup(job["remote"])
        return {"state": S.PUBLISHED, "post_id": media_id, "url": permalink,
                "detail": "Published as a Reel."}

    def _cleanup(self, remote):
        if remote.get("hosted_key"):
            self.host.delete(remote["hosted_key"])
