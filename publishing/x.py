"""X (formerly Twitter) video posts through the official X API v2.

* Sign-in: OAuth 2.0 Authorization Code with PKCE (S256), scopes
  tweet.read tweet.write users.read media.write offline.access
  (https://docs.x.com/fundamentals/authentication/oauth-2-0/authorization-code).
* Video: chunked upload - ``POST /2/media/upload/initialize`` (JSON),
  ``POST /2/media/upload/{id}/append`` (multipart, segments of at most 5 MB),
  ``POST /2/media/upload/{id}/finalize``, then
  ``GET /2/media/upload?command=STATUS&media_id=`` until processing succeeded
  (https://docs.x.com/x-api/media/quickstart/media-upload-chunked).
* Post: ``POST /2/tweets`` with ``media.media_ids``; ``data.id`` is the post.

Costs: the X API is pay-per-use (https://docs.x.com/x-api/getting-started/pricing).
Creating a post costs $0.015 per request (Dec 2026); the pricing page lists no
separate price for media upload. Chopify publishes to X only after you
acknowledge this in Settings, and only when you press Publish. A post request
whose answer was lost is never repeated automatically (it could post and be
charged twice).
"""
import base64
import json
import os
import secrets
import time
from urllib.parse import urlencode

from publishing import status as S
from publishing import transport
from publishing.base import (Adapter, NeedsConfiguration, NotConnected, PublishError,
                             RateLimited, TokenExpired, Transient, UnknownOutcome, body_json)

PLATFORM = "x"
AUTHORIZE = "https://x.com/i/oauth2/authorize"
API = "https://api.x.com"
TOKEN = f"{API}/2/oauth2/token"
REVOKE = f"{API}/2/oauth2/revoke"
SCOPES = ("tweet.read", "tweet.write", "users.read", "media.write", "offline.access")
SEGMENT = 4 * 1024 * 1024          # "keep each segment at or below 5 MB"
TEXT_MAX = 280                     # standard accounts; X Premium allows more
VIDEO_MAX_SECONDS = 20 * 60        # tweet_video, accounts without X Premium
VIDEO_MAX_BYTES = 8 * 1024 ** 3
VIDEO_MIN_SECONDS = 0.5
POST_PRICE_USD = 0.015
REFRESH_MARGIN = 120


class X(Adapter):
    platform = PLATFORM
    name = "X"
    mode = "direct"

    def __init__(self, vault, http=None, clock=time.time):
        self.vault, self.http, self.clock = vault, http, clock

    def app(self):
        return self.vault.read(PLATFORM, "app")

    def token(self):
        return self.vault.read(PLATFORM, "token")

    # ------------------------------------------------------------- HTTP
    def _client_headers(self):
        app = self.app()
        if app.get("client_secret"):          # confidential client (web app / bot)
            pair = f"{app['client_id']}:{app['client_secret']}".encode()
            return {"Authorization": "Basic " + base64.b64encode(pair).decode()}
        return {}

    def _check(self, status, headers, data, what):
        if status == 429:
            reset = headers.get("x-rate-limit-reset")
            wait = max(60, int(reset) - int(self.clock())) if str(reset or "").isdigit() else 900
            raise RateLimited(f"X rate limit reached for {what}; Chopify waits "
                              f"{wait // 60} min.", retry_after=wait)
        if status == 401:
            raise TokenExpired("X access expired or was revoked. Connect the account again.")
        if status == 402:
            raise PublishError("X refused the request: your developer account has no API "
                               "credits left (pay-per-use). Nothing was posted.")
        if status >= 500:
            raise Transient(f"X is temporarily unavailable (HTTP {status}).")
        if status >= 400:
            detail = data.get("detail") or data.get("title") or (
                (data.get("errors") or [{}])[0].get("message")) or f"HTTP {status}"
            raise PublishError(f"X refused {what}: {detail}")
        return data

    def _api(self, method, path, token, payload=None, raw=None, headers=None, what="the request"):
        hdrs = {"Authorization": f"Bearer {token}", **(headers or {})}
        if payload is not None:
            hdrs["Content-Type"] = "application/json"
            raw = json.dumps(payload).encode()
        status, rheaders, body = transport.request(method, API + path, hdrs, raw,
                                                   transport=self.http)
        return self._check(status, rheaders, body_json(body), what)

    # ------------------------------------------------------------- account
    def authorize_url(self, redirect, state, pkce):
        app = self.app()
        if not app.get("client_id"):
            raise NeedsConfiguration("Add your X app's OAuth 2.0 client ID first.")
        _, challenge = pkce
        return AUTHORIZE + "?" + urlencode({
            "response_type": "code", "client_id": app["client_id"], "redirect_uri": redirect,
            "scope": " ".join(SCOPES), "state": state, "code_challenge": challenge,
            "code_challenge_method": "S256"})

    def _token_request(self, form):
        app = self.app()
        status, headers, body = transport.request(
            "POST", TOKEN, {"Content-Type": "application/x-www-form-urlencoded",
                            **self._client_headers()},
            urlencode({**form, "client_id": app.get("client_id", "")}).encode(),
            transport=self.http)
        data = body_json(body)
        if status >= 500:
            raise Transient("X sign-in service is temporarily unavailable.")
        if status != 200 or not data.get("access_token"):
            message = data.get("error_description") or data.get("error") or status
            hidden = (app.get("client_secret"), form.get("code"), form.get("refresh_token"),
                      form.get("code_verifier"))
            raise TokenExpired(f"X refused the sign-in: {transport.redact(message, *hidden)}")
        return data

    def finish(self, code, redirect, verifier=None, **_):
        if not self.app().get("client_id"):
            raise NeedsConfiguration("Add your X app's OAuth 2.0 client ID first.")
        data = self._token_request({"grant_type": "authorization_code", "code": code,
                                    "redirect_uri": redirect, "code_verifier": verifier})
        token = self._token_from(data, {})
        me = self._api("GET", "/2/users/me?user.fields=username", token["access_token"],
                       what="the account lookup").get("data") or {}
        token.update(user_id=me.get("id"), username=me.get("username"), name=me.get("name"))
        self.vault.write(PLATFORM, "token", token)
        return {"username": token["username"], "scopes": token["scopes"]}

    def _token_from(self, data, previous):
        token = dict(previous)
        token.update(access_token=data["access_token"],
                     refresh_token=data.get("refresh_token") or token.get("refresh_token"),
                     expires_at=self.clock() + float(data.get("expires_in", 7200)),
                     scopes=str(data.get("scope") or " ".join(token.get("scopes", []))).split())
        self.vault.write(PLATFORM, "token", token)
        return token

    def access_token(self):
        token = self.token()
        if not token.get("access_token"):
            raise NotConnected("Connect an X account first.")
        if token.get("expires_at", 0) - REFRESH_MARGIN > self.clock():
            return token["access_token"]
        if not token.get("refresh_token"):
            raise TokenExpired("X access expired. Connect the account again.")
        data = self._token_request({"grant_type": "refresh_token",
                                    "refresh_token": token["refresh_token"]})
        return self._token_from(data, token)["access_token"]

    def connection(self):
        app, token = self.app(), self.token()
        info = {"platform": PLATFORM, "name": self.name, "mode": self.mode, "account": None,
                "reason": "", "can_publish": False,
                "app_configured": bool(app.get("client_id")),
                "costs_acknowledged": bool(app.get("costs_acknowledged")),
                "approval": "No app review. App permissions must be Read and write; each post "
                            "is billed to your developer account's API credits.",
                "cost": {"post_usd": POST_PRICE_USD,
                         "note": "X bills your developer account per request (pay-per-use): "
                                 f"${POST_PRICE_USD} per post created. The pricing page lists "
                                 "no separate price for media upload. Buy credits in the X "
                                 "Developer Console; Chopify never buys credits."},
                "requires": ["X developer app with OAuth 2.0 (PKCE)", "API credits "
                             "(pay-per-use)"]}
        if not info["app_configured"]:
            info.update(state=S.NEEDS_CONFIGURATION, reason="Add your X app's OAuth 2.0 "
                        "client ID (and secret for a confidential client).")
        elif not token.get("access_token"):
            info.update(state=S.NOT_CONNECTED, reason="Connect your X account.")
        else:
            info["account"] = {"id": token.get("user_id"), "name": token.get("username")}
            missing = [s for s in ("tweet.write", "media.write") if s not in token.get("scopes", [])]
            if missing:
                info.update(state=S.NOT_CONNECTED, reason=f"Permission missing ({', '.join(missing)}). "
                            "Connect again and allow it.")
            elif not info["costs_acknowledged"]:
                info.update(state=S.NEEDS_CONFIGURATION, reason="Confirm in Settings that "
                            "X charges your developer account per post.")
            else:
                info.update(state=S.CONNECTED, can_publish=True,
                            reason=f"Posts directly (about ${POST_PRICE_USD} per post).")
        info["label"] = S.CONNECTION_LABELS[info["state"]]
        return info

    def disconnect(self):
        token = self.token()
        revoked = False
        secret = token.get("refresh_token") or token.get("access_token")
        if secret and self.app().get("client_id"):
            try:
                status, _, _ = transport.request(
                    "POST", REVOKE, {"Content-Type": "application/x-www-form-urlencoded",
                                     **self._client_headers()},
                    urlencode({"token": secret, "client_id": self.app()["client_id"],
                               "token_type_hint": "refresh_token" if token.get("refresh_token")
                               else "access_token"}).encode(), transport=self.http)
                revoked = status == 200
            except Transient:
                revoked = False
        self.vault.delete(PLATFORM, "token")
        return {"disconnected": True, "revoked": revoked}

    # ------------------------------------------------------------- publishing
    def preflight(self, clip, options):
        import share
        problems = []
        if not self.app().get("costs_acknowledged"):
            problems.append("Confirm X API charges in Settings first.")
        length = share.x_length(options.get("text") or "")
        if length > TEXT_MAX:
            problems.append(f"Post text counts {length} of {TEXT_MAX} characters (standard "
                            "accounts; longer posts need X Premium).")
        seconds = clip.get("duration") or 0
        if seconds and not VIDEO_MIN_SECONDS <= seconds <= VIDEO_MAX_SECONDS:
            problems.append("X video posts must be 0.5 s to 20 min (accounts without Premium).")
        if clip["bytes"] > VIDEO_MAX_BYTES:
            problems.append("X video posts can be up to 8 GB.")
        return problems

    def _multipart(self, fields, data):
        boundary = "chopify" + secrets.token_hex(12)
        parts = []
        for name, value in fields.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
                         f'\r\n\r\n{value}\r\n'.encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="media"; '
                     'filename="clip.mp4"\r\nContent-Type: application/octet-stream\r\n\r\n'
                     .encode() + data + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        return b"".join(parts), f"multipart/form-data; boundary={boundary}"

    def run(self, job, update, progress):
        token = self.access_token()
        remote = job.setdefault("remote", {})
        options = job.get("options") or {}
        if remote.get("post_sent") and not remote.get("post_id"):
            raise UnknownOutcome("Chopify sent the post but lost X's answer. Check your X "
                                 "profile; retry only if the post is not there.")
        if not remote.get("media_ready"):
            if not remote.get("media_finalized"):
                size = os.path.getsize(job["file"])
                progress(S.UPLOADING, "Starting the X media upload")
                init = self._api("POST", "/2/media/upload/initialize", token,
                                 payload={"media_type": "video/mp4", "total_bytes": size,
                                          "media_category": "tweet_video"},
                                 what="the media upload").get("data") or {}
                media_id = init.get("id")
                if not media_id:
                    raise PublishError("X did not return a media ID.")
                update(remote={**remote, "media_id": media_id})
                count = max(1, -(-size // SEGMENT))
                with open(job["file"], "rb") as fh:
                    for index in range(count):
                        body, ctype = self._multipart({"segment_index": index}, fh.read(SEGMENT))
                        progress(S.UPLOADING, f"Uploading to X ({index + 1}/{count})",
                                 (index + 1) / count)
                        self._api("POST", f"/2/media/upload/{media_id}/append", token,
                                  raw=body, headers={"Content-Type": ctype},
                                  what="a media segment")
                final = self._api("POST", f"/2/media/upload/{media_id}/finalize", token,
                                  what="the media upload").get("data") or {}
                update(remote={**job["remote"], "media_finalized": self.clock()})
                info = final.get("processing_info")
                if not info or info.get("state") == "succeeded":
                    update(remote={**job["remote"], "media_ready": True})
                else:
                    return {"state": S.PROCESSING, "check_after": info.get("check_after_secs") or 5,
                            "detail": "X is processing the video"}
            else:
                data = self._api("GET", "/2/media/upload?" + urlencode(
                    {"command": "STATUS", "media_id": remote["media_id"]}), token,
                    what="the media status").get("data") or {}
                info = data.get("processing_info") or {}
                if info.get("state") == "failed":
                    raise PublishError(f"X could not process the video: "
                                       f"{(info.get('error') or {}).get('message') or 'failed'}.")
                if info and info.get("state") != "succeeded":
                    return {"state": S.PROCESSING, "check_after": info.get("check_after_secs") or 5,
                            "detail": "X is processing the video"}
                update(remote={**remote, "media_ready": True})
        progress(S.PROCESSING, "Creating the post")
        update(remote={**job["remote"], "post_sent": self.clock()})
        try:
            data = self._api("POST", "/2/tweets", token,
                             payload={"text": options.get("text") or "",
                                      "media": {"media_ids": [job["remote"]["media_id"]]}},
                             what="the post").get("data") or {}
        except RateLimited:
            update(remote={**job["remote"], "post_sent": None})   # 429: nothing was created
            raise
        except Transient as exc:
            # No answer, or a server error: the post may or may not exist.
            raise UnknownOutcome(f"{exc} The post may or may not have been created. Check "
                                 "your X profile; retry only if it is not there.") from exc
        except PublishError:
            update(remote={**job["remote"], "post_sent": None})   # refused: not created
            raise
        post_id = data.get("id")
        if not post_id:
            raise UnknownOutcome("X did not return a post ID. Check your profile before "
                                 "retrying.")
        update(remote={**job["remote"], "post_id": post_id})
        username = self.token().get("username")
        url = f"https://x.com/{username}/status/{post_id}" if username else None
        return {"state": S.PUBLISHED, "post_id": post_id, "url": url,
                "detail": "Posted on X."}
