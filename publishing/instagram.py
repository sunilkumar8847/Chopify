"""Instagram Reels through Meta's official Instagram Platform.

Two sign-in setups (both official):

* **Instagram API with Unified Login** - Meta's recommended setup for new
  integrations; new business-type apps use Facebook Login for Business
  automatically
  (https://developers.facebook.com/documentation/instagram-platform/instagram-api-with-unified-login/get-started).
  The login dialog ``https://www.facebook.com/dialog/oauth`` takes the Meta
  app ID, the Facebook Login for Business **configuration ID** (which holds
  the permissions and the Instagram account asset) and an **HTTPS** redirect
  URL saved in that configuration. The code is exchanged at
  ``graph.facebook.com/<v>/oauth/access_token`` for a Business Integration
  System User access token; ``/me?fields=client_business_id`` and
  ``/me/assigned_instagram_accounts?fields=id,username`` identify the shared
  Instagram professional account(s). Reels are uploaded straight to Meta
  (``upload_type=resumable`` + ``rupload.facebook.com``), so no public media
  hosting is needed.
* **Instagram API with Instagram Login** (legacy setups) - Business Login for
  Instagram on ``graph.instagram.com``; Meta fetches the video from a public
  HTTPS link, so it needs Chopify's media hosting. Kept unchanged.

A saved account keeps the setup it was connected with (``token["login"]``),
so switching the app settings never breaks an existing connection.

Instagram Login flow (content publishing):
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
import os
import re
import time
from urllib.parse import urlencode, urlsplit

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
# Instagram API with Unified Login (Facebook Login for Business)
LEGACY, UNIFIED = "instagram", "unified"
LOGIN_METHODS = (LEGACY, UNIFIED)
FB_DIALOG = "https://www.facebook.com/dialog/oauth"
FB_GRAPH = "https://graph.facebook.com"
RUPLOAD_HOST = "rupload.facebook.com"
UNIFIED_PERMISSIONS = ("instagram_basic", "instagram_content_publish")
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
    def _call(self, method, url, params=None, form=None, token=None, hide=()):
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
            saved = self.token().get("access_token")       # never echo any stored token
            message = transport.redact(message, token, saved, *hide)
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

    def login_method(self):
        """The setup the app settings ask for (new connections)."""
        method = self.app().get("login_method") or LEGACY
        return method if method in LOGIN_METHODS else LEGACY

    def account_login(self):
        """The setup the saved account was connected with (legacy tokens have none)."""
        token = self.token()
        return (token.get("login") or LEGACY) if token.get("access_token") else None

    def _graph(self):
        return FB_GRAPH if self.account_login() == UNIFIED else GRAPH

    @staticmethod
    def check_app(values):
        """Validate Instagram app settings before they are saved."""
        method = values.get("login_method")
        if method is not None and method not in LOGIN_METHODS:
            raise ValueError("Unknown Instagram login method (use Unified Login or "
                             "Instagram Login).")
        config = values.get("config_id")
        if config and not re.fullmatch(r"\d{5,30}", config):
            raise ValueError("The configuration ID is the number shown under Facebook Login "
                             "for Business > Configurations.")
        redirect = values.get("redirect_url")
        if redirect:
            parts = urlsplit(redirect)
            if parts.scheme != "https" or not parts.netloc or parts.fragment:
                raise ValueError("Meta requires an HTTPS redirect URL for Unified Login "
                                 "(for example https://your-site.example/meta/callback).")

    def redirect_uri(self, loopback):
        """The redirect to register: Studio's loopback address for Instagram
        Login, the HTTPS URL saved in the configuration for Unified Login."""
        if self.login_method() == UNIFIED:
            return self.app().get("redirect_url") or None
        return loopback

    def _unified_missing(self):
        app = self.app()
        names = (("app_id", "Meta App ID"), ("app_secret", "Meta App secret"),
                 ("config_id", "configuration ID"), ("redirect_url", "HTTPS redirect URL"))
        return [label for key, label in names if not app.get(key)]

    def authorize_url(self, redirect, state):
        app = self.app()
        if self.login_method() == UNIFIED:
            missing = self._unified_missing()
            if missing:
                raise NeedsConfiguration("Add your " + ", ".join(missing) + " first.")
            # Permissions and the Instagram account asset come from the
            # configuration; Meta recommends not sending scope with config_id.
            return FB_DIALOG + "?" + urlencode({
                "client_id": app["app_id"], "config_id": app["config_id"],
                "redirect_uri": app["redirect_url"], "response_type": "code",
                "state": state})
        if not app.get("app_id"):
            raise NeedsConfiguration("Add your Instagram App ID and App secret first.")
        return AUTHORIZE + "?" + urlencode({
            "client_id": app["app_id"], "redirect_uri": redirect, "response_type": "code",
            "scope": ",".join(SCOPES), "state": state})

    def finish(self, code, redirect, **_):
        app = self.app()
        if self.login_method() == UNIFIED:
            missing = [m for m in self._unified_missing() if m != "HTTPS redirect URL"]
            if missing:
                raise NeedsConfiguration("Add your " + ", ".join(missing) + " first.")
            data = self._call("GET", f"{FB_GRAPH}/{VERSION}/oauth/access_token", {
                "client_id": app["app_id"], "client_secret": app["app_secret"],
                "code": code}, hide=(app["app_secret"], code))
            if not data.get("access_token"):
                raise PublishError("Meta did not return an access token.")
            return self._save_unified(data["access_token"], data.get("expires_in"))
        if not app.get("app_id") or not app.get("app_secret"):
            raise NeedsConfiguration("Add your Instagram App ID and App secret first.")
        data = self._call("POST", TOKEN, form={
            "client_id": app["app_id"], "client_secret": app["app_secret"],
            "grant_type": "authorization_code", "redirect_uri": redirect, "code": code},
            hide=(app["app_secret"], code))
        first = (data.get("data") or [data])[0]
        short = first.get("access_token")
        if not short:
            raise PublishError("Instagram did not return an access token.")
        granted = first.get("permissions") or []
        if isinstance(granted, str):
            granted = granted.split(",")
        long = self._call("GET", f"{GRAPH}/access_token", {
            "grant_type": "ig_exchange_token", "client_secret": app["app_secret"]}, token=short,
            hide=(app["app_secret"],))
        return self._save_token(long["access_token"], int(long.get("expires_in") or LONG_LIVED),
                                granted)

    def use_token(self, access_token):
        """A token generated in the Meta App Dashboard: Unified Login > Generate
        access tokens, or Instagram business login > Generate token."""
        access_token = str(access_token or "").strip()
        if len(access_token) < 20 or any(c.isspace() for c in access_token):
            raise ValueError("Paste the whole access token from the Meta App Dashboard.")
        if self.login_method() == UNIFIED:
            return self._save_unified(access_token, None)
        return self._save_token(access_token, LONG_LIVED, None)

    def _save_unified(self, access_token, expires_in):
        """Identify the business and the shared Instagram account(s), then save."""
        me = self._call("GET", f"{FB_GRAPH}/{VERSION}/me", {"fields": "client_business_id"},
                        token=access_token)
        shared = self._call("GET", f"{FB_GRAPH}/{VERSION}/me/assigned_instagram_accounts",
                            {"fields": "id,username"}, token=access_token)
        accounts = [{"id": str(a["id"]), "username": a.get("username")}
                    for a in shared.get("data") or [] if a.get("id")]
        if not accounts:
            raise PublishError("No Instagram professional account was shared with Chopify. "
                               "Connect again and select your Instagram account in Meta's "
                               "login (the configuration must include Instagram accounts).")
        previous = self.token()
        chosen = next((a for a in accounts if previous.get("login") == UNIFIED
                       and a["id"] == previous.get("user_id")), accounts[0])
        expires_in = int(expires_in) if str(expires_in or "").isdigit() and \
            int(expires_in) > 0 else None
        token = {"login": UNIFIED, "access_token": access_token, "issued_at": self.clock(),
                 "expires_at": self.clock() + expires_in if expires_in else None,
                 "client_business_id": me.get("client_business_id"),
                 "user_id": chosen["id"], "username": chosen["username"],
                 "account_type": None, "accounts": accounts,
                 "permissions": list(UNIFIED_PERMISSIONS)}
        self.vault.write(PLATFORM, "token", token)
        return {"username": chosen["username"], "accounts": len(accounts)}

    def select_account(self, account_id):
        token = self.token()
        match = next((a for a in token.get("accounts") or []
                      if a["id"] == str(account_id or "")), None)
        if not token.get("access_token") or match is None:
            raise ValueError("That Instagram account was not shared with Chopify in the "
                             "Meta login.")
        token.update(user_id=match["id"], username=match["username"])
        self.vault.write(PLATFORM, "token", token)
        return {"username": match["username"]}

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

    def _expired(self, token):
        return token.get("expires_at") is not None and token["expires_at"] <= self.clock()

    def access_token(self):
        token = self.token()
        if not token.get("access_token"):
            raise NotConnected("Connect an Instagram professional account first.")
        if token.get("login") == UNIFIED:
            # Expiry is chosen in the configuration (default: never). Renewal
            # needs business_management, so an expired token means "connect again".
            if self._expired(token):
                raise TokenExpired("The Meta access token expired. Connect Instagram again.")
            return token["access_token"]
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
        method = self.login_method()
        login = self.account_login()
        needs_hosting = (login or method) == LEGACY
        requires = ["Instagram professional account (Business or Creator)"]
        if method == UNIFIED:
            requires += ["Meta app (business type) owned by a business portfolio, with "
                         "Instagram API with Unified Login",
                         "Facebook Login for Business configuration with your Instagram "
                         "account and the instagram_basic and instagram_content_publish "
                         "permissions",
                         "HTTPS redirect URL saved in that configuration"]
        else:
            requires += ["Meta app with Instagram API (Instagram Login)"]
        if needs_hosting:
            requires.append("Media hosting (S3-compatible, HTTPS)")
        configured = not self._unified_missing() if method == UNIFIED else \
            bool(app.get("app_id") and app.get("app_secret"))
        info = {"platform": PLATFORM, "name": self.name, "mode": self.mode,
                "account": None, "reason": "", "can_publish": False,
                "login_method": method, "account_login": login,
                "approval": ("Standard Access (granted when you save the configuration) "
                             "covers accounts with a role on your app, such as your own "
                             "account added as Instagram Tester. Other accounts need "
                             "Advanced Access through App Review and the app in Live mode."
                             if method == UNIFIED else
                             "Standard Access covers accounts with a role on your app "
                             "(Instagram tester). Accounts you don't own or manage need "
                             "Advanced Access through App Review."),
                "needs_hosting": needs_hosting, "requires": requires,
                "app_configured": configured}
        if token.get("access_token"):
            info["account"] = {"id": token.get("user_id"), "name": token.get("username"),
                               "type": token.get("account_type") or None}
            if login == UNIFIED:
                info["accounts"] = [{"id": a["id"], "name": a.get("username")}
                                    for a in token.get("accounts") or []]
            if self._expired(token) if login == UNIFIED else \
                    token.get("expires_at", 0) <= self.clock():
                info.update(state=S.NOT_CONNECTED, reason="The access token expired. "
                            "Connect again.")
            elif needs_hosting and not self.host.configured():
                info.update(state=S.NEEDS_CONFIGURATION, reason="Configure media hosting: "
                            "with Instagram Login, Instagram fetches the video from an "
                            "HTTPS link.")
            else:
                via = "Unified Login" if login == UNIFIED else "Instagram Login"
                info.update(state=S.CONNECTED, can_publish=True,
                            reason=f"Publishes Reels directly (connected with {via}).")
        elif not configured:
            if method == UNIFIED:
                reason = ("Add your " + ", ".join(self._unified_missing()) +
                          " (or paste a token generated in the App Dashboard).")
            else:
                reason = ("Add your Meta app's Instagram App ID and secret, or paste a "
                          "token from the App Dashboard.")
            info.update(state=S.NEEDS_CONFIGURATION, reason=reason)
        else:
            info.update(state=S.NOT_CONNECTED, reason="Connect your Instagram account.")
        info["label"] = S.CONNECTION_LABELS[info["state"]]
        return info

    def disconnect(self):
        # Instagram Login has no token revocation endpoint for this flow; the
        # user removes the app in Instagram (Settings > Apps and websites).
        unified = self.account_login() == UNIFIED
        self.vault.delete(PLATFORM, "token")
        note = ("Also remove Chopify's app from your business portfolio's connected apps "
                "in Meta Business settings." if unified else
                "Also remove the app in Instagram: Settings > Apps and websites.")
        return {"disconnected": True, "revoked": False, "note": note}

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

    def _reel_form(self, options):
        form = {"media_type": "REELS", "caption": options.get("caption") or "",
                "share_to_feed": "true" if options.get("share_to_feed", True) else "false"}
        if options.get("thumb_offset_ms") is not None:
            form["thumb_offset"] = str(int(options["thumb_offset_ms"]))
        return form

    def _upload_resumable(self, job, token, update, progress):
        """Unified Login: create a resumable REELS container, then send the
        file to rupload.facebook.com (no public hosting). A failed upload is
        sent again, from byte 0, into the same container."""
        remote = job["remote"]
        account = self.token()["user_id"]
        if not remote.get("container_id"):
            progress(S.UPLOADING, "Creating the Instagram Reel")
            data = self._call("POST", f"{FB_GRAPH}/{VERSION}/{account}/media",
                              form={**self._reel_form(job.get("options") or {}),
                                    "upload_type": "resumable"}, token=token)
            uri = str(data.get("uri") or "")
            if urlsplit(uri).scheme != "https" or urlsplit(uri).netloc != RUPLOAD_HOST:
                uri = f"https://{RUPLOAD_HOST}/ig-api-upload/{VERSION}/{data['id']}"
            update(remote={**remote, "container_id": data["id"], "upload_uri": uri,
                           "container_created": self.clock()})
            remote = job["remote"]
        size = os.path.getsize(job["file"])
        progress(S.UPLOADING, "Uploading the clip to Instagram")
        with open(job["file"], "rb") as fh:
            status, _, raw = transport.request(
                "POST", remote["upload_uri"],
                {"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(size),
                 "Content-Length": str(size)},
                fh, timeout=1800, transport=self.http)
        data = body_json(raw)
        if status >= 500 or (status >= 400 and (data.get("debug_info") or {}).get("retriable")):
            raise Transient(f"Instagram upload interrupted (HTTP {status}); Chopify sends "
                            "it again (nothing was published).")
        if status >= 400 or not data.get("success"):
            err, message = _error(data, status)
            raise PublishError("Instagram refused the upload: " +
                               transport.redact(message, token))
        update(remote={**job["remote"], "uploaded": self.clock(),
                       "container_created": self.clock()})
        return {"state": S.PROCESSING, "check_after": 15,
                "detail": "Instagram is processing the video"}

    def run(self, job, update, progress):
        token = self.access_token()
        account = self.token()["user_id"]
        graph = self._graph()
        unified = graph == FB_GRAPH
        remote = job.setdefault("remote", {})
        options = job.get("options") or {}
        if unified and not remote.get("uploaded"):
            return self._upload_resumable(job, token, update, progress)
        if not remote.get("container_id"):
            if not remote.get("hosted_url") or remote.get("hosted_expires", 0) < self.clock() + 600:
                progress(S.UPLOADING, "Uploading the clip to your media hosting")
                hosted = self.host.upload(job["file"], job["id"])
                update(remote={**remote, "hosted_key": hosted["key"],
                               "hosted_url": hosted["url"],
                               "hosted_expires": hosted["expires_at"]})
                remote = job["remote"]
            progress(S.UPLOADING, "Creating the Instagram Reel")
            form = {**self._reel_form(options), "video_url": remote["hosted_url"]}
            data = self._call("POST", f"{GRAPH}/{VERSION}/{account}/media", form=form,
                              token=token)
            update(remote={**remote, "container_id": data["id"],
                           "container_created": self.clock()})
            remote = job["remote"]
            return {"state": S.PROCESSING, "check_after": 15,
                    "detail": "Instagram is processing the video"}
        container = remote["container_id"]
        info = self._call("GET", f"{graph}/{VERSION}/{container}",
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
        try:
            limit = self._call("GET", f"{graph}/{VERSION}/{account}/content_publishing_limit",
                               {"fields": "quota_usage,config"}, token=token)
        except PublishError as exc:
            # Unified Login docs do not list this endpoint; when Meta refuses it
            # (not a rate limit or expired token), media_publish still enforces
            # the limit itself.
            if not unified or type(exc) is not PublishError:
                raise
            limit = {}
        row = (limit.get("data") or [{}])[0]
        total = (row.get("config") or {}).get("quota_total")
        if total is not None and row.get("quota_usage", 0) >= total:
            raise RateLimited(f"This Instagram account reached its limit of {total} "
                              "API-published posts in 24 hours.", retry_after=3600)
        progress(S.PROCESSING, "Publishing the Reel")
        update(remote={**remote, "publish_sent": self.clock()})
        try:
            data = self._call("POST", f"{graph}/{VERSION}/{account}/media_publish",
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
            permalink = self._call("GET", f"{graph}/{VERSION}/{media_id}",
                                   {"fields": "permalink"}, token=token).get("permalink")
        except PublishError:
            pass
        self._cleanup(job["remote"])
        return {"state": S.PUBLISHED, "post_id": media_id, "url": permalink,
                "detail": "Published as a Reel."}

    def _cleanup(self, remote):
        if remote.get("hosted_key"):
            self.host.delete(remote["hosted_key"])
