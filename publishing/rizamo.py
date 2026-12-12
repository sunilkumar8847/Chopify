"""Instagram Reels through Rizamo's REST API (https://docs.rizamo.com/), on
Rizamo's free plan. TikTok is not published through Rizamo (manual export).

Rizamo connects the social account with its own official sign-in (connect
links, ``GET /v1/connect/{network}``) and publishes through the network's API.
Chopify never sees an Instagram password or developer secret: it holds only
your Rizamo API key, encrypted in the DPAPI vault.

Zero-cost rules (https://rizamo.com/pricing/, https://rizamo.com/legal/terms/
section 13, read Dec 7, 2026): the first 2 accounts are free; a third is
billed, not refused. Chopify creates a connect link only for Instagram and only
while the team has fewer than 2 accounts, and before every write it reads the
accounts again and requires at most 2 accounts, all with ``billing`` "active"
("covered by the plan", https://docs.rizamo.com/api/accounts/list).

Publishing (one job = one approved account, locked when it is queued):
1. ``POST /v1/media`` -> signed upload part(s) -> ``GET /v1/media/{id}`` until
   ``ready``. A definitive media failure starts a new upload (new media ID and
   key), at most MAX_MEDIA_ROUNDS times, and only before any post exists.
2. ``POST /v1/posts/validate``, then ``POST /v1/posts`` as a draft. A lost
   answer is resolved by looking the post up (``GET /v1/posts`` by account and
   time, matching this job's media); if it is not found, the same request
   with the same key is sent only within 23 hours of the first (Rizamo then
   replays the first answer), never later.
3. ``POST /v1/posts/{id}/publish`` for that draft only, then
   ``GET /v1/posts/{id}`` until the target is ``published`` or ``failed``.
   The publish request is sent once; no answer, 5xx, 409 or 429 is uncertain.
   After the publish request, anything uncertain is "Publication status
   unknown" (``PublicationUnknown``). Chopify never makes a new post for that
   job: only Rizamo reporting the target "published" or "failed" moves it on
   A "failed" target is never published again by Chopify (Rizamo's publish
   "also sends every failed target again" without a documented check of the
   network), and neither is an "unknown" one: you check the account.
Idempotency keys (kept by Rizamo for 24 hours, never for 5xx/409/429) protect
repeated requests; the job's saved state protects everything else.
"""
import json
import os
import time
from urllib.parse import urlencode, urlsplit

from publishing import status as S
from publishing import transport
from publishing.base import (NeedsConfiguration, NotConnected, NotEligible, PublishError,
                             PublicationUnknown, RateLimited, Transient, UnknownOutcome,
                             body_json)

PROVIDER = "rizamo"
API = "https://api.rizamo.com/v1"
API_HOST = "api.rizamo.com"
FREE_ACCOUNTS = 2
NETWORKS = ("instagram", "tiktok")      # shown (and counted) in Settings
# Chopify connects and publishes only Instagram through Rizamo. TikTok's
# Content Sharing Guidelines list "a utility tool to help upload contents to the
# account(s) you or your team manages" as not acceptable, and Rizamo's
# Acceptable Use Policy says "If a Network would not allow something directly,
# do not do it through Rizamo": TikTok stays a manual export.
CONNECT_NETWORKS = ("instagram",)
PUBLISH_NETWORKS = ("instagram",)
# https://docs.rizamo.com/api/accounts/list: billing "active" = "covered by the
# plan" (on the free plan: one of the 2 free accounts); "awaiting_payment" and
# "paused" are not, and anything else (missing, new values) is not trusted.
FREE_BILLING = ("active",)
# status "connected" works; "expiring" still works until reconnectBy.
USABLE_STATUS = ("connected", "expiring")
MAX_MEDIA_ROUNDS = 3
# Rizamo keeps an answer for 24 hours: within that time the same request with
# the same key "gets the first answer ... A post is not created a second time"
# (https://docs.rizamo.com/errors, Retries). Chopify resends only well inside it.
IDEMPOTENCY_WINDOW = 23 * 3600
# After a publish request: how many checks while Rizamo still shows the draft
# before it becomes "Publication status unknown" (never sent again by itself).
PUBLISH_CHECKS = 12
MEDIA_KEYS = ("media_id", "media_uploaded", "media_ready")
NETWORK_NAMES = {"instagram": "Instagram", "tiktok": "TikTok"}
# https://docs.rizamo.com/channels/instagram (reel) and /channels/tiktok (video)
LIMITS = {
    "instagram": {"min": 3, "max": 15 * 60, "bytes": 300 * 1024 * 1024, "text": 2200,
                  "format": "reel"},
    "tiktok": {"min": 3, "max": 60 * 60, "bytes": 1024 ** 3, "text": 2200, "format": "video"},
}
POLL_SECONDS = 30
MEDIA_POLL_SECONDS = 10
CONSENT = ("I saw this post, the account's name and these choices, and I agree to "
           "TikTok's Music Usage Confirmation (and its Branded Content Policy for a paid "
           "partnership).")
X_ZERO_COST = ("Zero-cost mode: Chopify does not publish to X (neither natively nor "
               "through Rizamo). Prepare the manual export package and post it yourself.")
TIKTOK_MANUAL = ("TikTok is a manual export: Chopify prepares the video, caption and "
                 "instructions, and you post it yourself in TikTok. Chopify does not publish "
                 "to TikTok automatically (TikTok's rules for posting tools).")


class Conflict(PublishError):
    """HTTP 409 ("The object's state does not allow it now"). Rizamo does not
    say whether a 409 had any effect, so after a publish request it is an
    uncertain outcome, never proof that nothing happened."""


class _MediaFailed(Exception):
    """The upload cannot be used, and a new upload can fix it: a new round."""


def _upload_status(status, headers=None):
    """What a status from Rizamo's signed upload (or completion) link means.

    Only an expired or vanished link (403, 404, 410: "Expired -> 403" in
    https://docs.rizamo.com/api/media/create) is fixed by a new upload. A
    rate limit or timeout repeats the same upload. Anything that says the file
    or the request is wrong (400, 411, 413, 415, 422 ...) or that the link
    refused authentication (401) stops: uploading the same file again cannot
    fix it."""
    if status < 400:
        return
    if status in (403, 404, 410):
        raise _MediaFailed(f"Rizamo's upload link expired (HTTP {status}).")
    if status == 429:
        retry = str((headers or {}).get("retry-after") or "")
        raise RateLimited("Rizamo's upload is rate limited; Chopify waits.",
                          retry_after=int(retry) if retry.isdigit() else 60)
    if status == 408 or status >= 500:
        raise Transient(f"Upload to Rizamo interrupted (HTTP {status}); Chopify sends the "
                        "same upload again (nothing was posted).")
    if status == 401:
        raise PublishError("Rizamo's upload link refused authentication (HTTP 401). Nothing "
                           "was posted; Chopify does not upload again by itself.")
    raise PublishError(f"Rizamo refused the video (HTTP {status}): uploading the same file "
                       "again would not help. Nothing was posted; check the file or use the "
                       "manual export package.")


def _message(data, status):
    err = data.get("error") if isinstance(data.get("error"), dict) else {}
    return err.get("code") or "", err.get("message") or f"HTTP {status}"


def _key_ok(key):
    return isinstance(key, str) and key.startswith("rz_") and len(key) >= 16 and \
        not any(c.isspace() for c in key)


class Rizamo:
    """The Rizamo account (API key, profile, connected accounts) and its HTTP."""

    def __init__(self, vault, http=None, clock=time.time):
        self.vault, self.http, self.clock = vault, http, clock

    # ------------------------------------------------------------- storage
    def app(self):
        return self.vault.read(PROVIDER, "app")

    def state(self):
        return self.vault.read(PROVIDER, "state")

    def configured(self):
        return bool(self.app().get("api_key"))

    # ------------------------------------------------------------- HTTP
    def request(self, method, path, payload=None, query=None, idem=None, key=None):
        key = key or self.app().get("api_key")
        if not key:
            raise NeedsConfiguration("Add your Rizamo API key in Settings → Publishing "
                                     "accounts → Rizamo.")
        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode()
        if idem:
            headers["Idempotency-Key"] = idem
        url = API + path + ("?" + urlencode(query) if query else "")
        status, rheaders, raw = transport.request(method, url, headers, body,
                                                  transport=self.http)
        data = body_json(raw)
        if status < 400:
            return data
        code, message = _message(data, status)
        message = transport.redact(message, key)
        if status == 401:
            raise NotConnected("Rizamo refused the API key (deleted, expired or mistyped). "
                               "Save a valid key in Settings.")
        if status == 403:
            raise NeedsConfiguration(f"The Rizamo API key lacks a permission: {message}")
        if status == 429:
            retry = str((rheaders or {}).get("retry-after") or "")
            raise RateLimited("Rizamo rate limit reached; Chopify waits.",
                              retry_after=int(retry) if retry.isdigit() else 60)
        if code == "idempotency_key_in_use":
            raise RateLimited("Rizamo is still handling the same request; Chopify checks "
                              "again shortly.", retry_after=15)
        if status >= 500:
            raise Transient(f"Rizamo is temporarily unavailable (HTTP {status}).")
        if status == 409:
            raise Conflict(f"Rizamo cannot do this now: {message}")
        raise PublishError(f"Rizamo refused the request: {message}")

    # ------------------------------------------------------------- account
    def configure(self, values):
        """Save (and first validate) the API key; choose the profile."""
        values = values or {}
        changes = {}
        key = str(values.get("api_key") or "").strip()
        if key:
            if not _key_ok(key):
                raise ValueError("Paste the whole Rizamo API key (it starts with rz_).")
            self.request("GET", "/profiles", key=key)        # refused key -> error
            changes["api_key"] = key
        if "profile_id" in values:
            profile = str(values.get("profile_id") or "").strip()
            if profile and not profile.startswith("prof_"):
                raise ValueError("A Rizamo profile ID starts with prof_.")
            changes["profile_id"] = profile
        if not changes:
            raise ValueError("Enter a Rizamo API key.")
        self.vault.update(PROVIDER, "app", changes)
        return self.refresh()

    def refresh(self):
        """Read profiles and every account the key can see (the source of truth)."""
        try:
            profiles = [{"id": p.get("id"), "name": p.get("name")}
                        for p in self.request("GET", "/profiles").get("items") or []]
            accounts, cursor = [], None
            for _ in range(20):
                page = self.request("GET", "/accounts", query={"cursor": cursor} if cursor
                                    else None)
                accounts += page.get("items") or []
                cursor = page.get("nextCursor")
                if not cursor:
                    break
        except PublishError as exc:
            state = {**self.state(), "error": str(exc), "checked_at": self.clock()}
            self.vault.write(PROVIDER, "state", state)
            raise
        keep = ("id", "profileId", "network", "handle", "name", "status", "billing",
                "connectionId", "formats", "capabilities")
        state = {"profiles": profiles, "checked_at": self.clock(), "error": None,
                 "accounts": [{k: a.get(k) for k in keep} for a in accounts]}
        app = self.app()
        ids = [p["id"] for p in profiles]
        if ids and app.get("profile_id") not in ids:
            self.vault.update(PROVIDER, "app", {"profile_id": ids[0]})
        self.vault.write(PROVIDER, "state", state)
        return self.status()

    def profile_id(self):
        return self.app().get("profile_id") or ""

    def accounts(self):
        return self.state().get("accounts") or []

    def account_for(self, network):
        profile = self.profile_id()
        mine = [a for a in self.accounts() if a.get("network") == network and
                (not profile or a.get("profileId") == profile)]
        return next((a for a in mine if a.get("status") != "disconnected"),
                    mine[0] if mine else None)

    def cost_problem(self):
        """Why using Rizamo now could cost money, or None."""
        accounts = self.accounts()
        if len(accounts) > FREE_ACCOUNTS:
            return (f"Your Rizamo team has {len(accounts)} accounts; only {FREE_ACCOUNTS} "
                    "are free. Remove the extra account in Rizamo; Chopify does not publish "
                    "until then.")
        unpaid = [a for a in accounts if a.get("billing") not in FREE_BILLING]
        if unpaid:
            return ("A Rizamo account is not on the free plan "
                    f"(billing: {unpaid[0].get('billing')}). Chopify does not use it.")
        return None

    def status(self):
        app, state = self.app(), self.state()
        accounts = self.accounts()
        by_network = {}
        for network in NETWORKS:
            acc = self.account_for(network)
            by_network[network] = None if not acc else {
                "id": acc.get("id"), "handle": acc.get("handle"), "name": acc.get("name"),
                "status": acc.get("status"), "billing": acc.get("billing")}
        problem = self.cost_problem()
        return {"configured": bool(app.get("api_key")),
                "api_key": self.vault.public(PROVIDER, "app").get("api_key", ""),
                "profile_id": app.get("profile_id"), "profiles": state.get("profiles") or [],
                "accounts": by_network, "account_count": len(accounts),
                "max_accounts": FREE_ACCOUNTS,
                "others": [{"network": a.get("network"), "handle": a.get("handle")}
                           for a in accounts if a.get("network") not in NETWORKS],
                "free_plan": problem is None, "cost_problem": problem,
                "error": state.get("error"), "checked_at": state.get("checked_at")}

    def connect_link(self, network):
        """A connect link, only when it cannot create a paid (third) account."""
        if network == "tiktok":
            raise NotEligible(TIKTOK_MANUAL)
        if network not in CONNECT_NETWORKS:
            raise ValueError("Chopify connects only Instagram through Rizamo.")
        self.refresh()                                  # count from Rizamo, not a cache
        accounts = self.accounts()
        existing = self.account_for(network)
        query = {"profileId": self.profile_id()}
        if existing and existing.get("status") in ("expiring", "disconnected") and \
                existing.get("connectionId"):
            # Renewing an existing login adds no account.
            query = {"connectionId": existing["connectionId"]}
        elif existing:
            raise ValueError(f"{NETWORK_NAMES[network]} is already connected "
                             f"(@{existing.get('handle') or existing.get('id')}). Chopify "
                             "uses one account per network.")
        elif len(accounts) >= FREE_ACCOUNTS:
            raise NotEligible(f"Your Rizamo team already has {len(accounts)} accounts. A "
                              "third account is charged by Rizamo, so Chopify will not "
                              "create a connect link. Remove an account first.")
        problem = self.cost_problem()
        if problem:
            raise NotEligible(problem)
        if not query.get("profileId") and "connectionId" not in query:
            raise NeedsConfiguration("Rizamo has no profile for this key yet. Create one in "
                                     "Rizamo, then save the key again.")
        data = self.request("GET", f"/connect/{network}", query=query)
        url = str(data.get("url") or "")
        if urlsplit(url).scheme != "https":
            raise PublishError("Rizamo did not return a connect link.")
        return {"url": url, "expires_at": data.get("expiresAt")}

    def remove_account(self, account_id):
        known = [a for a in self.accounts() if a.get("id") == account_id]
        if not known:
            raise ValueError("Unknown Rizamo account.")
        try:
            result = self.request("DELETE", f"/accounts/{account_id}")
        except NeedsConfiguration as exc:
            raise NeedsConfiguration(f"{exc}. Only a team owner, or a key an owner allowed "
                                     "to remove accounts, can remove one: remove it in the "
                                     "Rizamo web app instead.") from exc
        self.refresh()
        return {"removed": True, "posts": result.get("posts")}

    def creator_info(self, account_id):
        return self.request("GET", f"/accounts/{account_id}/tiktok/creator-info")


class RizamoChannel:
    """One network (Instagram or TikTok) published through Rizamo."""

    def __init__(self, provider, platform):
        if platform not in PUBLISH_NETWORKS:
            raise ValueError(f"Chopify does not publish {platform} through Rizamo.")
        self.rz, self.platform = provider, platform
        self.name = NETWORK_NAMES[platform]
        self.limits = LIMITS[platform]

    def connection(self):
        st = self.rz.status()
        info = {"platform": self.platform, "name": self.name, "provider": PROVIDER,
                "provider_name": "Rizamo", "mode": "direct", "account": None,
                "can_publish": False, "reason": "",
                "requires": ["Rizamo API key (free plan: 2 accounts)",
                             f"{self.name} account connected through Rizamo"]}
        if self.platform == "tiktok":
            info["direct_post"] = {"enabled": True, "reason": "Posted through Rizamo."}
            info["consent"] = CONSENT
            info["video_privacy"] = "TikTok videos posted through Rizamo are public."
        acc = st["accounts"].get(self.platform)
        if not st["configured"]:
            info.update(state=S.NEEDS_CONFIGURATION, reason="Add your Rizamo API key in "
                        "Settings → Publishing accounts → Rizamo.")
        elif not acc:
            info.update(state=S.NOT_CONNECTED, reason=f"Connect {self.name} in Settings → "
                        "Publishing accounts → Rizamo.")
        else:
            info["account"] = {"id": acc["id"], "name": acc.get("handle") or acc.get("name")}
            if st["cost_problem"]:
                info.update(state=S.NOT_ELIGIBLE, reason=st["cost_problem"])
            elif acc.get("status") == "disconnected":
                info.update(state=S.NOT_CONNECTED, reason=f"Rizamo lost the {self.name} "
                            "login. Reconnect it in Settings.")
            else:
                info.update(state=S.CONNECTED, can_publish=True,
                            reason=f"Publishes through Rizamo (free plan).")
        info["label"] = S.CONNECTION_LABELS[info["state"]]
        return info

    def _account(self):
        acc = self.rz.account_for(self.platform)
        if not acc:
            raise NotConnected(f"Connect {self.name} through Rizamo first.")
        return acc

    def creator_info(self):
        """TikTok creator info in the shape Studio's Direct Post form uses."""
        if self.platform != "tiktok":
            raise ValueError("Creator info is a TikTok feature.")
        data = self.rz.creator_info(self._account()["id"])
        return {"creator_nickname": data.get("nickname"),
                "creator_username": data.get("username"),
                "privacy_level_options": data.get("privacyLevels") or [],
                "comment_disabled": bool(data.get("commentDisabled")),
                "duet_disabled": bool(data.get("duetDisabled")),
                "stitch_disabled": bool(data.get("stitchDisabled")),
                "max_video_post_duration_sec": data.get("maxVideoSeconds"),
                "provider": PROVIDER}

    def preflight(self, clip, options):
        import share
        problems = []
        lim = self.limits
        seconds = clip.get("duration") or 0
        if seconds and not lim["min"] <= seconds <= lim["max"]:
            span = "15 min" if lim["max"] == 900 else "1 h"
            problems.append(f"Video is {seconds:.0f} s; {self.name} through Rizamo takes "
                            f"{lim['min']} s to {span}. Chopify never trims it: use the "
                            "manual export instead.")
        if clip.get("bytes", 0) > lim["bytes"]:
            problems.append(f"Video is {clip['bytes'] // 2**20} MB; {self.name} through "
                            f"Rizamo takes up to {lim['bytes'] // 2**20} MB. Use the manual "
                            "export instead.")
        text = options.get("caption") if self.platform == "instagram" else options.get("title")
        if share.utf16_length(text or "") > lim["text"]:
            problems.append(f"Text is longer than {lim['text']} characters.")
        if self.platform == "tiktok":
            creator = self.creator_info()
            most = creator.get("max_video_post_duration_sec")
            if most and seconds > most:
                problems.append(f"This TikTok account can post videos up to {most} s "
                                f"(the clip is {seconds:.0f} s). Use the manual export.")
            if options.get("mode") != "direct":
                problems.append("Through Rizamo TikTok posts directly: choose the post "
                                "settings.")
            if options.get("privacy_level") != "everyone":
                problems.append("Choose who can see this post. TikTok videos posted through "
                                "Rizamo are public, so choose Everyone (or use the native "
                                "draft upload).")
            if options.get("brand_content") and options.get("privacy_level") == "only_me":
                problems.append("A paid partnership cannot be private.")
            if creator.get("comment_disabled") and not options.get("disable_comment"):
                problems.append("This account has comments off: keep them off.")
            if not options.get("consent"):
                problems.append("Confirm TikTok's Music Usage Confirmation to post.")
            if not isinstance(options.get("ai_generated"), bool):
                problems.append("Say whether the video is AI-generated (TikTok requires it).")
        problem = self.rz.cost_problem()
        if problem:
            problems.append(problem)
        return problems

    # ------------------------------------------------------------- publishing
    def _locked_id(self, job):
        """The Rizamo account you approved in the review: set by the server when
        the job was queued, never taken from the browser afterwards."""
        locked = (job.get("options") or {}).get("locked_account_id") or \
            (job.get("account") or {}).get("id")
        if not locked:
            raise NotEligible("This job has no approved account. Nothing was sent: review "
                              "and publish it again.")
        return str(locked)

    def _verify(self, job):
        """Server-side checks right before every write (upload, post, publish):
        the account count and billing from Rizamo now, and the exact account you
        approved, still connected to the configured profile."""
        self.rz.refresh()
        problem = self.rz.cost_problem()
        if problem:
            raise NotEligible(problem)
        locked = self._locked_id(job)
        approved = (job.get("account") or {}).get("name") or locked
        acc = next((a for a in self.rz.accounts() if a.get("id") == locked), None)
        if not acc:
            raise NotEligible(f"The {self.name} account you approved (@{approved}) is no "
                              "longer in Rizamo. Nothing was sent; review the post again.")
        if acc.get("network") != self.platform:
            raise NotEligible(f"The approved account is not a {self.name} account. "
                              "Nothing was sent.")
        if acc.get("profileId") != self.rz.profile_id():
            raise NotEligible(f"The approved {self.name} account is no longer in your "
                              "Rizamo profile. Nothing was sent.")
        if acc.get("status") not in USABLE_STATUS:
            raise NotEligible(f"Rizamo lost the {self.name} login (status: "
                              f"{acc.get('status') or 'unknown'}). Reconnect it in Settings; "
                              "nothing was sent.")
        if acc.get("billing") not in FREE_BILLING:
            raise NotEligible(f"The {self.name} account is not covered by your free plan "
                              f"(billing: {acc.get('billing') or 'unknown'}). Nothing was "
                              "sent.")
        return acc

    def _target(self, job, account_id):
        options = job.get("options") or {}
        target = {"accountId": account_id, "format": self.limits["format"]}
        if self.platform == "instagram":
            ig = {"shareToFeed": bool(options.get("share_to_feed", True))}
            if options.get("thumb_offset_ms") is not None:
                ig["coverOffsetMs"] = int(options["thumb_offset_ms"])
            target["options"] = {"instagram": ig}
        else:
            target["options"] = {"tiktok": {
                "disableComments": bool(options.get("disable_comment")),
                "disableDuet": bool(options.get("disable_duet")),
                "disableStitch": bool(options.get("disable_stitch")),
                "isYourBrand": bool(options.get("brand_organic")),
                "isBrandedContent": bool(options.get("brand_content")),
                "isAiGenerated": bool(options.get("ai_generated")),
                "consent": options.get("consent") is True}}
        return target

    def _text(self, job):
        options = job.get("options") or {}
        key = "caption" if self.platform == "instagram" else "title"
        return options.get(key) or ""

    # ------------------------------------------------------------- media
    def _media_round(self, remote):
        return int(remote.get("media_round") or 1)

    def _next_media_round(self, job, update, reason):
        """A definitive media failure (nothing can be posted with it): start a
        new upload with a new media ID and a new Idempotency-Key, at most
        MAX_MEDIA_ROUNDS in all. Only before any post exists."""
        remote = job["remote"]
        rnd = self._media_round(remote)
        clean = {k: v for k, v in remote.items() if k not in MEDIA_KEYS}
        failed = list(remote.get("failed_media") or []) + [remote.get("media_id")]
        if rnd >= MAX_MEDIA_ROUNDS:
            update(remote={**clean, "failed_media": failed, "media_exhausted": True})
            raise PublishError(f"{reason} Chopify tried {rnd} uploads and stopped; nothing "
                               "was posted. Use the manual export package instead.")
        update(remote={**clean, "failed_media": failed, "media_round": rnd + 1})
        return {"state": S.UPLOADING, "check_after": 5,
                "detail": f"{reason} Starting upload {rnd + 1} of {MAX_MEDIA_ROUNDS} "
                          "(nothing was posted)."}

    def _upload(self, job, update, progress):
        remote = job["remote"]
        size = os.path.getsize(job["file"])
        ctype = "video/quicktime" if job["file"].lower().endswith(".mov") else "video/mp4"
        progress(S.UPLOADING, "Preparing the upload to Rizamo")
        data = self.rz.request("POST", "/media", payload={
            "contentType": ctype, "size": size, "profileId": self.rz.profile_id()},
            idem=f"chopify-{job['id']}-media-{self._media_round(remote)}")
        media = data.get("media") or {}
        if not media.get("id"):
            raise PublishError("Rizamo did not return a media ID.")
        update(remote={**remote, "media_id": media["id"]})
        upload = data.get("upload") or {}
        parts = upload.get("parts") or []
        if sum(int(p.get("size") or 0) for p in parts) not in (0, size):
            raise _MediaFailed("Rizamo's upload plan did not match the clip size.")
        offset = 0
        with open(job["file"], "rb") as fh:
            for index, part in enumerate(parts):
                url, length = str(part.get("url") or ""), int(part.get("size") or 0)
                if urlsplit(url).scheme != "https":
                    raise PublishError("Rizamo returned an upload link that is not HTTPS.")
                fh.seek(offset)
                chunk = fh.read(length)
                offset += length
                progress(S.UPLOADING, f"Uploading to Rizamo ({index + 1}/{len(parts)})",
                         (index + 1) / len(parts))
                headers = {str(k): str(v) for k, v in (part.get("headers") or {}).items()
                           if str(k).lower() != "authorization"}
                headers["Content-Length"] = str(len(chunk))
                status, rheaders, _ = transport.request(part.get("method") or "PUT", url,
                                                        headers, chunk, timeout=900,
                                                        transport=self.rz.http)
                _upload_status(status, rheaders)
        complete = upload.get("complete")
        if isinstance(complete, dict) and complete.get("url"):
            curl = str(complete["url"])
            if urlsplit(curl).scheme != "https":
                raise PublishError("Rizamo returned a completion link that is not HTTPS.")
            if urlsplit(curl).netloc == API_HOST:
                self.rz.request(complete.get("method") or "POST",
                                curl.split(API, 1)[1] if curl.startswith(API) else
                                urlsplit(curl).path)
            else:
                status, rheaders, _ = transport.request(complete.get("method") or "POST", curl,
                                                        {}, None, transport=self.rz.http)
                _upload_status(status, rheaders)
        update(remote={**job["remote"], "media_uploaded": self.rz.clock()})

    def _media(self, job, update, progress):
        """The upload stage. Returns a result while the media is not ready yet."""
        remote = job["remote"]
        if remote.get("media_exhausted"):
            raise PublishError(f"Chopify already tried {MAX_MEDIA_ROUNDS} uploads; nothing was "
                               "posted. Use the manual export package instead.")
        try:
            if not remote.get("media_uploaded"):
                self._verify(job)
                self._upload(job, update, progress)
                remote = job["remote"]
            data = self.rz.request("GET", f"/media/{remote['media_id']}")
            media = data.get("media") if isinstance(data.get("media"), dict) else data
            if media.get("status") == "failed":
                # Rizamo documents no reason for a failed media. One new upload
                # covers a damaged transfer; a second failure means the file
                # itself is the problem, and uploading it again cannot help.
                if remote.get("processing_failed"):
                    update(remote={**remote, "media_exhausted": True})
                    raise PublishError("Rizamo could not process this video twice; uploading "
                                       "it again would not help. Nothing was posted. Check "
                                       "the file, or use the manual export package.")
                update(remote={**remote, "processing_failed": True})
                raise _MediaFailed("Rizamo could not process the video.")
        except _MediaFailed as exc:
            return self._next_media_round(job, update, str(exc))
        if media.get("status") != "ready":
            return {"state": S.UPLOADING, "check_after": MEDIA_POLL_SECONDS,
                    "detail": "Rizamo is receiving the video"}
        update(remote={**remote, "media_ready": True})
        return None

    # ------------------------------------------------------------- posts
    def _find_post(self, job):
        """After a lost or uncached answer to POST /posts: the post that holds
        this job's media, on the approved account (GET /posts filters by account
        and time; each post lists its media). Posts given up earlier are skipped."""
        remote = job["remote"]
        since = float(remote.get("post_requested") or job.get("created") or 0) - 3600
        query = {"accountId": self._locked_id(job), "profileId": self.rz.profile_id(),
                 "from": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(max(since, 0))),
                 "order": "asc", "limit": 100}
        skip = set(remote.get("abandoned_posts") or [])
        for _ in range(10):
            page = self.rz.request("GET", "/posts", query=query)
            for post in page.get("items") or []:
                ids = {m.get("id") if isinstance(m, dict) else m for m in post.get("media") or []}
                if remote.get("media_id") in ids and post.get("id") not in skip:
                    return post.get("id")
            if not page.get("nextCursor"):
                return None
            query = {**query, "cursor": page["nextCursor"]}
        return None

    def _create_post(self, job, update, progress):
        remote = job["remote"]
        rnd = int(remote.get("round") or 0)
        if remote.get("post_requested"):
            # The answer to POST /posts was lost (or was a 5xx, 409 or 429, which
            # Rizamo does not keep). A post found by its media is used. Rizamo
            # does not document how soon a new post shows in GET /posts, so an
            # empty lookup proves nothing: the only automatic recovery is the
            # documented one, the same request with the same key within 24
            # hours of the first. After that, you reconcile it.
            found = self._find_post(job)
            if found:
                update(remote={**remote, "post_id": found, "account_id": self._locked_id(job)})
                return None
            if self.rz.clock() - float(remote["post_requested"]) > IDEMPOTENCY_WINDOW:
                raise UnknownOutcome(
                    "Chopify asked Rizamo for this post over 24 hours ago, the answer was lost, "
                    "and the post is not in Rizamo's list (which may lag). Asking again could "
                    "make a second draft, so Chopify stops. Check Rizamo's Posts for a draft of "
                    "this clip (delete it, or publish it from Rizamo), then cancel this job. "
                    "Nothing was published.")
        acc = self._verify(job)
        body = {"profileId": self.rz.profile_id(), "text": self._text(job),
                "targets": [self._target(job, acc["id"])],
                "mediaIds": [remote["media_id"]], "status": "draft"}
        check = self.rz.request("POST", "/posts/validate", payload=body,
                                idem=f"chopify-{job['id']}-validate-{rnd}")
        if not check.get("ok", False):
            found = [str(p.get("message") if isinstance(p, dict) else p)
                     for p in check.get("problems") or []] or ["Rizamo found a problem."]
            raise PublishError("Rizamo checked the post: " + " ".join(found))
        progress(S.PROCESSING, "Creating the post in Rizamo (draft)")
        # The first attempt's time: the 24-hour window counts from it.
        update(remote={**job["remote"],
                       "post_requested": job["remote"].get("post_requested") or self.rz.clock()})
        post = self.rz.request("POST", "/posts", payload=body,
                               idem=f"chopify-{job['id']}-post-{rnd}")
        if not post.get("id"):
            raise Transient("Rizamo did not return a post ID; Chopify looks for the post.")
        update(remote={**job["remote"], "post_id": post["id"], "account_id": acc["id"]})
        return None

    def run(self, job, update, progress):
        remote = job.setdefault("remote", {})
        if remote.get("provider_failed"):
            raise PublishError("Rizamo reported this post failed; Chopify does not publish it "
                               "again. Check the account and use the manual export package.")
        self._locked_id(job)
        if not remote.get("post_id") and not remote.get("post_requested") and \
                not remote.get("media_ready"):
            waiting = self._media(job, update, progress)
            if waiting:
                return waiting
            remote = job["remote"]
        if remote.get("post_id") and (remote.get("publish_sent") or remote.get("reconcile")):
            return self._poll(job, update)
        if not remote.get("post_id"):
            waiting = self._create_post(job, update, progress)
            if waiting:
                return waiting
            remote = job["remote"]
        # Publish the draft we hold (never a new post).
        self._verify(job)
        progress(S.PROCESSING, "Publishing through Rizamo")
        n = int(remote.get("publish_n") or 0)
        update(remote={**remote, "publish_sent": self.rz.clock()})
        try:
            self.rz.request("POST", f"/posts/{remote['post_id']}/publish",
                            idem=f"chopify-{job['id']}-publish-{remote.get('round') or 0}-{n}")
        except (Transient, RateLimited, Conflict) as exc:
            # 5xx, a lost answer, 409 or 429: Rizamo does not say the request
            # did nothing. It stays sent; only the post's status decides, and
            # the request is never sent again by itself.
            update(remote={**job["remote"], "publish_uncertain": exc.__class__.__name__})
        except PublishError:
            # Any other 4xx is Rizamo's kept answer refusing the request. A
            # retry by you uses a new key, or the refusal would be replayed.
            update(remote={**job["remote"], "publish_sent": None,
                           "publish_n": int(job["remote"].get("publish_n") or 0) + 1})
            raise
        return {"state": S.PROCESSING, "check_after": POLL_SECONDS,
                "detail": f"{self.name} is publishing the post"}

    def _poll(self, job, update):
        """Read the post Rizamo holds for this job (reconciliation)."""
        remote = job["remote"]
        post = self.rz.request("GET", f"/posts/{remote['post_id']}")
        target = next((t for t in post.get("targets") or []
                       if t.get("accountId") == remote.get("account_id")), None) or {}
        state = target.get("status")
        settled = {k: v for k, v in remote.items() if k != "reconcile"}
        if state == "published":
            update(remote=settled)
            return {"state": S.PUBLISHED, "post_id": post.get("id"), "url": target.get("url"),
                    "detail": f"{self.name} confirmed the post (through Rizamo)."}
        if state == "failed":
            err = target.get("error")
            reason = err.get("message") if isinstance(err, dict) else err
            # Rizamo defines failed as "Not published: error says why", but does
            # not say it checks the network first, and its publish call "also
            # sends every failed target again" with no duplicate check. So this
            # job is never retried (queue.provider_failed): you check the account.
            update(remote={**settled, "publish_sent": None, "provider_failed": self.rz.clock()})
            raise PublishError(
                f"Rizamo reports the {self.name} post failed: {reason or 'no reason given'}. "
                f"Chopify does not publish it again, because a failed status does not prove "
                f"it is not on {self.name}. Check the account (and Rizamo's Posts); if the post "
                f"is not there, post the clip from the manual export package.")
        if state == "unknown":
            # Rizamo leaves unknown targets alone and says to check the network.
            # Chopify never posts again from here, whatever anyone confirms: only
            # Rizamo reporting "published" or "failed" for this post moves it on.
            update(remote=settled)
            raise PublicationUnknown(
                f"Rizamo could not tell whether the {self.name} post went out. Check the "
                f"account on {self.name}. Chopify will not post this clip again by itself: "
                "\"Check again\" reads the post in Rizamo; if the post is not on the account, "
                "post it from the manual export package.")
        if post.get("status") == "draft" and state in (None, "pending"):
            # Rizamo still shows the draft: the publish request may not have
            # arrived, or may still be running ("still running after 5
            # minutes" runs again). Nothing documents which, so Chopify waits
            # and then asks you; it never sends the publish request again.
            checks = int(remote.get("publish_checks") or 0) + 1
            if checks < PUBLISH_CHECKS:
                update(remote={**settled, "publish_checks": checks})
                return {"state": S.PROCESSING, "check_after": POLL_SECONDS,
                        "detail": "Waiting for Rizamo to start publishing"}
            update(remote={**settled, "publish_checks": checks})
            raise PublicationUnknown(
                f"Rizamo still shows the {self.name} post as a draft after the publish request. "
                "Chopify cannot tell whether the request arrived and does not send it again by "
                f"itself. Check {self.name} and Rizamo's Posts: if it is not out, publish the draft "
                "from Rizamo's web app and press \"Check again\", or use the manual export.")
        update(remote=settled)
        return {"state": S.PROCESSING, "check_after": POLL_SECONDS,
                "detail": f"{self.name} is publishing the post"}


class Route:
    """The publishing route of one platform: native adapter, Rizamo or manual
    export only. A job keeps the provider it was queued with; a provider that is
    not available is refused, never replaced by another automated one.
    Native-only actions (sign-in, tokens) go to the native adapter."""

    def __init__(self, platform, native, rizamo, routes, manual_reason=X_ZERO_COST,
                 native_allowed=lambda: True):
        self.platform, self.native, self.rizamo, self.routes = platform, native, rizamo, routes
        self.manual_reason, self.native_allowed = manual_reason, native_allowed
        self.name = native.name

    def __getattr__(self, name):
        return getattr(self.native, name)

    def route(self):
        return self.routes()[self.platform]

    def _for(self, provider):
        if provider == PROVIDER and self.rizamo is not None:
            return self.rizamo
        return self.native

    def connection(self):
        route = self.route()
        if route == "manual":
            return {"platform": self.platform, "name": self.name, "provider": "manual",
                    "provider_name": "Manual export", "mode": "manual", "account": None,
                    "can_publish": False, "state": S.NOT_ELIGIBLE,
                    "label": S.CONNECTION_LABELS[S.NOT_ELIGIBLE], "reason": self.manual_reason,
                    "requires": []}
        info = self._for(route).connection()
        if route != PROVIDER:
            info.update(provider="native", provider_name="Official API (your app)")
        return info

    def preflight(self, clip, options):
        route = self.route()
        if route == "manual":
            return [self.manual_reason]
        return self._for(route).preflight(clip, options)

    def run(self, job, update, progress):
        """Server-side guard: whatever the job says, only an allowed route runs."""
        provider = (job.get("options") or {}).get("provider") or "native"
        if self.route() == "manual" or provider == "manual":
            raise NotEligible(self.manual_reason)
        if provider == PROVIDER:
            if self.rizamo is None:
                raise NotEligible(f"Chopify does not publish {self.name} through Rizamo. "
                                  "Nothing was sent.")
            return self.rizamo.run(job, update, progress)
        if not self.native_allowed():
            raise NotEligible(self.manual_reason)
        return self.native.run(job, update, progress)

    def creator_info(self):
        if self.route() == "manual":
            raise ValueError(self.manual_reason)
        return self._for(self.route()).creator_info()
