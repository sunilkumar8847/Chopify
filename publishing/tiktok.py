"""TikTok through the official Content Posting API
(https://developers.tiktok.com/doc/content-posting-api-get-started).

Two workflows:

* **Upload (draft)** - scope ``video.upload``: ``POST
  /v2/post/publish/inbox/video/init/``, the video is sent in chunks to the
  returned ``upload_url`` and lands in the creator's TikTok inbox. The creator
  finishes editing and posting in TikTok. Statuses: "Draft uploaded to
  TikTok" (upload finished, TikTok processing it), "Awaiting the creator to
  complete publishing inside TikTok" (SEND_TO_USER_INBOX) and "Published" only
  when TikTok reports PUBLISH_COMPLETE.
* **Direct Post** - scope ``video.publish``: creator info is queried, the user
  picks the privacy level from the creator's own options (no default) and the
  interaction settings, then ``POST /v2/post/publish/video/init/``.

TikTok's guidelines: Direct Post API clients must serve a wide audience;
"a utility tool for uploading content to accounts that you or your team
manage" is not acceptable, and unaudited clients can only post privately
(SELF_ONLY) for at most 5 users in 24 hours. A local tool used for your own
channels does not qualify, so Direct Post stays disabled unless you confirm in
Settings that your TikTok app passed TikTok's audit for a public-audience
product. Chopify adds no watermark or promotional branding to the video.
"""
import hashlib
import os
import time
from urllib.parse import urlencode

from publishing import status as S
from publishing import transport
from publishing.base import (Adapter, NeedsApproval, NeedsConfiguration, NotConnected,
                             NotEligible, PublishError, RateLimited, TokenExpired,
                             Transient, body_json)

PLATFORM = "tiktok"
AUTHORIZE = "https://www.tiktok.com/v2/auth/authorize/"
API = "https://open.tiktokapis.com"
TOKEN = f"{API}/v2/oauth/token/"
REVOKE = f"{API}/v2/oauth/revoke/"
SCOPE_UPLOAD, SCOPE_PUBLISH = "video.upload", "video.publish"
CHUNK = 10 * 1024 * 1024           # 5-64 MB chunks; a file under 5 MB goes whole
MIN_CHUNK, MAX_LAST = 5 * 1024 * 1024, 128 * 1024 * 1024
MAX_SECONDS_UPLOAD = 10 * 60       # "longest video ... via the initialize Upload Video endpoint"
TITLE_MAX = 2200                   # UTF-16 units
STATUS_POLL = 10
INBOX_POLL = 15 * 60               # after the draft reached the inbox: check now and then
INBOX_WATCH_DAYS = 7
REFRESH_MARGIN = 300
CONSENT = ("By posting, you agree to TikTok's Music Usage Confirmation.")
POLICY = ("TikTok allows Direct Post only for apps that serve a wide audience. A tool "
          "for uploading to accounts you or your team manage is not acceptable, and "
          "unaudited apps can only post privately (SELF_ONLY). Use the draft upload, "
          "or confirm in Settings that your app passed TikTok's audit.")


def chunk_plan(size):
    """(chunk_size, total_chunk_count) per TikTok's media transfer rules."""
    if size <= CHUNK:                 # under 5 MB it must be one chunk; up to 10 MB one is fine
        return size, 1
    return CHUNK, size // CHUNK       # the last chunk takes the remainder (< 2 x 10 MB)


class TikTok(Adapter):
    platform = PLATFORM
    name = "TikTok"

    def __init__(self, vault, http=None, clock=time.time):
        self.vault, self.http, self.clock = vault, http, clock

    # ------------------------------------------------------------- HTTP
    def _api(self, method, path, token, payload=None, raw=None, headers=None, url=None):
        import json
        hdrs = {"Authorization": f"Bearer {token}"} if token else {}
        if payload is not None:
            hdrs["Content-Type"] = "application/json; charset=UTF-8"
            raw = json.dumps(payload).encode()
        hdrs.update(headers or {})
        status, _, body = transport.request(method, url or API + path, hdrs, raw,
                                            transport=self.http)
        data = body_json(body)
        err = data.get("error") or {}
        code = err.get("code")
        if status == 429 or code == "rate_limit_exceeded":
            raise RateLimited("TikTok rate limit reached; Chopify retries later.",
                              retry_after=60)
        if code in ("spam_risk_too_many_posts", "spam_risk_user_banned_from_posting"):
            raise RateLimited(f"TikTok limits how often this account can post ({code}).",
                              retry_after=3600)
        if code == "unaudited_client_can_only_post_to_private_accounts":
            raise NeedsApproval("Your TikTok app is not audited: it can only post to "
                                "private accounts. TikTok's audit lifts this.")
        if code in ("access_token_invalid", "scope_not_authorized") or status == 401:
            raise TokenExpired("TikTok access expired or lacks permission. Connect again.")
        if status >= 500:
            raise Transient(f"TikTok is temporarily unavailable (HTTP {status}).")
        if status >= 400 or (code and code != "ok"):
            raise PublishError(f"TikTok refused the request: {err.get('message') or code or status}")
        return data.get("data") or {}

    # ------------------------------------------------------------- account
    def app(self):
        return self.vault.read(PLATFORM, "app")

    def token(self):
        return self.vault.read(PLATFORM, "token")

    def direct_enabled(self):
        app = self.app()
        return bool(app.get("direct_post_audited")) and SCOPE_PUBLISH in self.token().get(
            "scopes", [])

    def authorize_url(self, redirect, state, pkce):
        app = self.app()
        if not app.get("client_key"):
            raise NeedsConfiguration("Add your TikTok app's client key and secret first.")
        scopes = ["user.info.basic", SCOPE_UPLOAD]
        if app.get("direct_post_audited"):
            scopes.append(SCOPE_PUBLISH)
        # Login Kit for Desktop: "use hex encoding of SHA256 to generate the code
        # challenge" (not the base64url form of RFC 7636 that X uses).
        verifier, _ = pkce
        challenge = hashlib.sha256(verifier.encode()).hexdigest()
        return AUTHORIZE + "?" + urlencode({
            "client_key": app["client_key"], "scope": ",".join(scopes),
            "response_type": "code", "redirect_uri": redirect, "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256"})

    def _token_request(self, form):
        app = self.app()
        status, _, body = transport.request(
            "POST", TOKEN, {"Content-Type": "application/x-www-form-urlencoded"},
            urlencode({"client_key": app.get("client_key", ""),
                       "client_secret": app.get("client_secret", ""), **form}).encode(),
            transport=self.http)
        data = body_json(body)
        if status >= 500:
            raise Transient("TikTok sign-in service is temporarily unavailable.")
        if status != 200 or not data.get("access_token"):
            message = data.get("error_description") or data.get("error") or status
            hidden = (app.get("client_secret"), form.get("code"), form.get("refresh_token"),
                      form.get("code_verifier"))
            raise TokenExpired(f"TikTok refused the sign-in: "
                               f"{transport.redact(message, *hidden)}")
        return data

    def finish(self, code, redirect, verifier=None, **_):
        app = self.app()
        if not app.get("client_key") or not app.get("client_secret"):
            raise NeedsConfiguration("Add your TikTok app's client key and secret first.")
        data = self._token_request({"code": code, "grant_type": "authorization_code",
                                    "redirect_uri": redirect, "code_verifier": verifier})
        return self._store(data)

    def _store(self, data, previous=None):
        token = dict(previous or {})
        token.update(access_token=data["access_token"],
                     refresh_token=data.get("refresh_token") or token.get("refresh_token"),
                     expires_at=self.clock() + float(data.get("expires_in", 86400)),
                     refresh_expires_at=self.clock() + float(data.get("refresh_expires_in", 0)
                                                              or 365 * 86400),
                     open_id=data.get("open_id") or token.get("open_id"),
                     scopes=[s.strip() for s in str(data.get("scope", "")).split(",") if s.strip()]
                     or token.get("scopes", []))
        self.vault.write(PLATFORM, "token", token)
        if not previous:
            user = self._api("GET", "/v2/user/info/?fields=open_id,display_name,avatar_url",
                             token["access_token"]).get("user") or {}
            token["display_name"] = user.get("display_name")
            self.vault.write(PLATFORM, "token", token)
        return {"name": token.get("display_name"), "scopes": token["scopes"]}

    def access_token(self):
        token = self.token()
        if not token.get("access_token"):
            raise NotConnected("Connect a TikTok account first.")
        if token.get("expires_at", 0) - REFRESH_MARGIN > self.clock():
            return token["access_token"]
        if not token.get("refresh_token") or token.get("refresh_expires_at", 0) <= self.clock():
            raise TokenExpired("TikTok access expired. Connect the account again.")
        data = self._token_request({"grant_type": "refresh_token",
                                    "refresh_token": token["refresh_token"]})
        self._store(data, previous=token)          # refresh tokens rotate
        return data["access_token"]

    def connection(self):
        app, token = self.app(), self.token()
        info = {"platform": PLATFORM, "name": self.name, "account": None, "reason": "",
                "can_publish": False, "mode": "draft",
                "app_configured": bool(app.get("client_key") and app.get("client_secret")),
                "direct_post": {"enabled": False, "reason": POLICY},
                "approval": "TikTok grants video.upload (draft upload) only after it approves "
                            "the Content Posting API for your app. Direct Post (video.publish) "
                            "also needs TikTok's audit.",
                "requires": ["TikTok developer app with Login Kit (desktop) and the Content "
                             "Posting API", "video.upload scope (draft upload)",
                             "Audit for public Direct Post (video.publish)"],
                "consent": CONSENT}
        if not info["app_configured"]:
            info.update(state=S.NEEDS_CONFIGURATION,
                        reason="Add your TikTok app's client key and secret.")
        elif not token.get("access_token"):
            info.update(state=S.NOT_CONNECTED, reason="Connect your TikTok account.")
        elif token.get("refresh_expires_at", 0) <= self.clock() and \
                token.get("expires_at", 0) <= self.clock():
            info.update(state=S.NOT_CONNECTED, reason="TikTok access expired. Connect again.")
        else:
            info["account"] = {"id": token.get("open_id"), "name": token.get("display_name")}
            scopes = token.get("scopes", [])
            if SCOPE_UPLOAD not in scopes:
                info.update(state=S.NEEDS_APPROVAL, reason="The video.upload permission was "
                            "not granted. TikTok must approve the Content Posting API for "
                            "your app first.")
            else:
                info.update(state=S.CONNECTED, can_publish=True,
                            reason="Uploads a draft to your TikTok inbox; you post it in TikTok.")
            if self.direct_enabled():
                info["mode"] = "direct"
                info["direct_post"] = {"enabled": True, "reason": "Direct Post enabled: you "
                                       "confirmed your app passed TikTok's audit."}
                info["reason"] = "Posts directly with the privacy you choose."
        info["label"] = S.CONNECTION_LABELS[info["state"]]
        return info

    def creator_info(self):
        if not self.direct_enabled():
            raise NotEligible(POLICY)
        return self._api("POST", "/v2/post/publish/creator_info/query/", self.access_token(),
                         payload={})

    def disconnect(self):
        token = self.token()
        app = self.app()
        revoked = False
        if token.get("access_token") and app.get("client_key"):
            try:
                status, _, _ = transport.request(
                    "POST", REVOKE, {"Content-Type": "application/x-www-form-urlencoded"},
                    urlencode({"client_key": app["client_key"],
                               "client_secret": app.get("client_secret", ""),
                               "token": token["access_token"]}).encode(), transport=self.http)
                revoked = status == 200
            except Transient:
                revoked = False
        self.vault.delete(PLATFORM, "token")
        return {"disconnected": True, "revoked": revoked}

    # ------------------------------------------------------------- publishing
    def preflight(self, clip, options):
        import share
        problems = []
        direct = options.get("mode") == "direct"
        if direct and not self.direct_enabled():
            return [POLICY]
        seconds = clip.get("duration") or 0
        if not direct and seconds > MAX_SECONDS_UPLOAD:
            problems.append("TikTok's upload API accepts videos up to 10 minutes.")
        if direct:
            creator = self.creator_info()
            if options.get("privacy_level") not in (creator.get("privacy_level_options") or []):
                problems.append("Choose who can see this post (TikTok requires a choice; "
                                "there is no default).")
            limit = creator.get("max_video_post_duration_sec")
            if limit and seconds > limit:
                problems.append(f"This creator can post videos up to {limit} s.")
            if share.utf16_length(options.get("title") or "") > TITLE_MAX:
                problems.append(f"Caption is longer than {TITLE_MAX} UTF-16 units.")
            if not options.get("consent"):
                problems.append("Confirm TikTok's Music Usage Confirmation to post.")
        return problems

    def run(self, job, update, progress):
        token = self.access_token()
        remote = job.setdefault("remote", {})
        options = job.get("options") or {}
        direct = options.get("mode") == "direct"
        if not remote.get("uploaded"):
            size = os.path.getsize(job["file"])
            chunk, count = chunk_plan(size)
            source = {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk,
                      "total_chunk_count": count}
            progress(S.UPLOADING, "Starting the TikTok upload")
            if direct:
                if not self.direct_enabled():
                    raise NotEligible(POLICY)
                post_info = {"title": options.get("title") or "",
                             "privacy_level": options["privacy_level"],
                             "disable_comment": bool(options.get("disable_comment")),
                             "disable_duet": bool(options.get("disable_duet")),
                             "disable_stitch": bool(options.get("disable_stitch")),
                             "brand_content_toggle": bool(options.get("brand_content")),
                             "brand_organic_toggle": bool(options.get("brand_organic"))}
                data = self._api("POST", "/v2/post/publish/video/init/", token,
                                 payload={"post_info": post_info, "source_info": source})
            else:
                data = self._api("POST", "/v2/post/publish/inbox/video/init/", token,
                                 payload={"source_info": source})
            publish_id, upload_url = data.get("publish_id"), data.get("upload_url")
            if not publish_id or not upload_url:
                raise PublishError("TikTok did not return an upload address.")
            update(remote={**remote, "publish_id": publish_id})
            with open(job["file"], "rb") as fh:
                for index in range(count):
                    start = index * chunk
                    end = size - 1 if index == count - 1 else start + chunk - 1
                    fh.seek(start)
                    part = fh.read(end - start + 1)
                    progress(S.UPLOADING, f"Uploading to TikTok ({index + 1}/{count})",
                             (index + 1) / count)
                    status, _, _ = transport.request(
                        "PUT", upload_url, {"Content-Type": "video/mp4",
                                            "Content-Length": str(len(part)),
                                            "Content-Range": f"bytes {start}-{end}/{size}"},
                        part, timeout=600, transport=self.http)
                    if status >= 500:
                        raise Transient(f"TikTok upload interrupted (HTTP {status}); the "
                                        "upload starts again (nothing was posted).")
                    if status not in (200, 201, 206):
                        raise PublishError(f"TikTok refused the upload (HTTP {status}).")
            update(remote={**job["remote"], "uploaded": self.clock()})
            if not direct:
                return {"state": S.DRAFT_UPLOADED, "check_after": STATUS_POLL,
                        "detail": "Draft uploaded to TikTok; TikTok is preparing it for "
                                  "your inbox."}
            return {"state": S.PROCESSING, "check_after": STATUS_POLL,
                    "detail": "TikTok is processing the video"}
        data = self._api("POST", "/v2/post/publish/status/fetch/", token,
                         payload={"publish_id": remote["publish_id"]})
        state = data.get("status")
        if state == "FAILED":
            raise PublishError(f"TikTok could not publish the video "
                               f"({data.get('fail_reason') or 'no reason given'}).")
        if state == "PUBLISH_COMPLETE":
            ids = data.get("publicaly_available_post_id") or []
            name = self.token().get("display_name")
            return {"state": S.PUBLISHED, "post_id": str(ids[0]) if ids else None,
                    "url": None,
                    "detail": ("Published on TikTok." if ids else
                               "TikTok reports the post complete; its public ID appears "
                               "after moderation" + (" (private posts have none)." if direct
                                                     else ".")),
                    "account": name}
        if state == "SEND_TO_USER_INBOX":
            first = remote.get("inbox_at") or self.clock()
            if not remote.get("inbox_at"):
                update(remote={**remote, "inbox_at": first})
            if self.clock() - first > INBOX_WATCH_DAYS * 86400:
                return {"state": S.AWAITING_USER, "check_after": None,
                        "detail": "Draft still waiting in your TikTok inbox; Chopify stopped "
                                  "checking after 7 days."}
            return {"state": S.AWAITING_USER, "check_after": INBOX_POLL,
                    "detail": "Open the TikTok app: the draft is in your inbox. Finish "
                              "editing and post it there."}
        if not direct:
            return {"state": S.DRAFT_UPLOADED, "check_after": STATUS_POLL,
                    "detail": "Draft uploaded to TikTok; TikTok is preparing it for "
                              "your inbox."}
        return {"state": S.PROCESSING, "check_after": STATUS_POLL,
                "detail": "TikTok is processing the video"}
