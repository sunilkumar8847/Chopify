"""Temporary HTTPS hosting of one rendered clip, for platforms that fetch
the video from a URL (Instagram's content publishing API: "the media must be
hosted on a publicly accessible server").

Chopify never exposes the projects folder, opens a port or starts a tunnel.
Instead it uploads only the selected clip to an S3-compatible bucket you
configure (AWS S3, Cloudflare R2, Backblaze B2, MinIO...) under a random
name, gives the platform a time-limited presigned GET URL (AWS Signature V4,
query-string authentication) and deletes the object when the platform has
processed it - or at the latest after the retention window (``sweep``).
Nothing is uploaded when hosting is not configured.
"""
import datetime
import hashlib
import hmac
import json
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

from publishing import transport
from publishing.base import NeedsConfiguration, PublishError, Transient

PLATFORM = "media_host"
RETENTION_HOURS = 24          # delete anything still hosted after this long
URL_HOURS_DEFAULT = 6
URL_HOURS_MAX = 24 * 7        # SigV4 presigned URLs last at most 7 days


def _sign(key, message):
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def presign(config, method, key, expires, now=None):
    """AWS Signature V4 presigned URL for ``key`` (UNSIGNED-PAYLOAD)."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    endpoint = urlsplit(config["endpoint"].rstrip("/"))
    region = config.get("region") or "auto"
    if config.get("virtual_host"):
        host = f"{config['bucket']}.{endpoint.netloc}"
        path = "/" + quote(key, safe="/-_.~")
    else:
        host = endpoint.netloc
        path = f"/{quote(config['bucket'], safe='-_.~')}/" + quote(key, safe="/-_.~")
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = now.strftime("%Y%m%d")
    scope = f"{day}/{region}/s3/aws4_request"
    params = {"X-Amz-Algorithm": "AWS4-HMAC-SHA256",
              "X-Amz-Credential": f"{config['access_key_id']}/{scope}",
              "X-Amz-Date": amz_date, "X-Amz-Expires": str(int(expires)),
              "X-Amz-SignedHeaders": "host"}
    query = "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}"
                     for k, v in sorted(params.items()))
    canonical = "\n".join([method, path, query, f"host:{host}\n", "host", "UNSIGNED-PAYLOAD"])
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                         hashlib.sha256(canonical.encode()).hexdigest()])
    signing = _sign(_sign(_sign(_sign(("AWS4" + config["secret_access_key"]).encode(), day),
                                region), "s3"), "aws4_request")
    signature = hmac.new(signing, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"https://{host}{path}?{query}&X-Amz-Signature={signature}"


class MediaHost:
    def __init__(self, vault, clock=time.time, http=None):
        self.vault = vault
        self.clock = clock
        self.http = http
        self.lock = threading.Lock()

    # ------------------------------------------------------------ config
    def config(self):
        return self.vault.read(PLATFORM, "app")

    def configured(self):
        c = self.config()
        return all(c.get(k) for k in ("endpoint", "bucket", "access_key_id",
                                      "secret_access_key"))

    def status(self):
        c = self.vault.public(PLATFORM, "app")
        return {"configured": self.configured(),
                "endpoint": c.get("endpoint"), "bucket": c.get("bucket"),
                "region": c.get("region"), "prefix": c.get("prefix") or "chopify-temp/",
                "url_hours": int(c.get("url_hours") or URL_HOURS_DEFAULT),
                "access_key_id": c.get("access_key_id"),
                "secret_access_key": c.get("secret_access_key"),
                "virtual_host": bool(c.get("virtual_host")),
                "hosted_now": len(self._ledger())}

    def configure(self, values):
        clean = {}
        for key in ("endpoint", "bucket", "region", "prefix", "access_key_id",
                    "secret_access_key"):
            if key in values:
                clean[key] = str(values[key] or "").strip()
        if clean.get("endpoint"):
            parts = urlsplit(clean["endpoint"])
            if parts.scheme != "https" or not parts.netloc or parts.path not in ("", "/"):
                raise ValueError("The storage endpoint must be an https:// address with "
                                 "no path, for example https://<account>.r2.cloudflarestorage.com")
        if "url_hours" in values:
            hours = int(values["url_hours"])
            if not 1 <= hours <= URL_HOURS_MAX:
                raise ValueError(f"Link lifetime must be 1 to {URL_HOURS_MAX} hours.")
            clean["url_hours"] = hours
        if "virtual_host" in values:
            clean["virtual_host"] = bool(values["virtual_host"])
        if clean.get("prefix") and (".." in clean["prefix"] or clean["prefix"].startswith("/")):
            raise ValueError("The prefix must be a plain folder name such as chopify-temp/.")
        return self.vault.update(PLATFORM, "app", clean)

    def remove(self):
        self.vault.delete(PLATFORM, "app")

    # ------------------------------------------------------------ ledger
    @property
    def ledger_path(self):
        return self.vault.dir / "hosted.json"

    def _ledger(self):
        try:
            return json.loads(self.ledger_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_ledger(self, data):
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.ledger_path.with_suffix(".tmp")
        temp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        temp.replace(self.ledger_path)

    # ------------------------------------------------------------ objects
    def upload(self, file, job_id=""):
        """Upload one clip; returns {"key", "url", "expires_at"}."""
        if not self.configured():
            raise NeedsConfiguration("Media hosting is not configured (Settings → "
                                     "Publishing → Media hosting). Instagram needs a public "
                                     "HTTPS link to fetch the video.")
        c = self.config()
        file = Path(file)
        prefix = (c.get("prefix") or "chopify-temp/").strip("/") + "/"
        key = f"{prefix}{secrets.token_urlsafe(18)}{file.suffix.lower()}"
        size = file.stat().st_size
        with self.lock:
            ledger = self._ledger()
            ledger[key] = {"created": self.clock(), "job": job_id, "bytes": size}
            self._save_ledger(ledger)
        with open(file, "rb") as body:
            status, _, data = transport.request(
                "PUT", presign(c, "PUT", key, 3600), {"Content-Length": str(size),
                                                      "Content-Type": "video/mp4"},
                body, timeout=1800, transport=self.http)
        if status not in (200, 201):
            self._forget(key)
            raise (Transient if status >= 500 else PublishError)(
                f"The storage service refused the upload (HTTP {status}). Check the media "
                "hosting settings.")
        hours = int(c.get("url_hours") or URL_HOURS_DEFAULT)
        return {"key": key, "url": presign(c, "GET", key, hours * 3600),
                "expires_at": self.clock() + hours * 3600}

    def delete(self, key):
        """Delete one hosted object (best effort; remembered until it works)."""
        if not key:
            return True
        c = self.config()
        if not c:
            return False
        try:
            status, _, _ = transport.request("DELETE", presign(c, "DELETE", key, 600),
                                             {}, None, timeout=60, transport=self.http)
        except Transient:
            return False
        if status in (200, 202, 204, 404):
            self._forget(key)
            return True
        return False

    def _forget(self, key):
        with self.lock:
            ledger = self._ledger()
            ledger.pop(key, None)
            self._save_ledger(ledger)

    def sweep(self, active_jobs=()):
        """Delete hosted clips past the retention window, or whose job is done."""
        removed = 0
        for key, info in list(self._ledger().items()):
            old = self.clock() - info.get("created", 0) > RETENTION_HOURS * 3600
            if old or (info.get("job") and info["job"] not in active_jobs):
                removed += bool(self.delete(key))
        return removed
