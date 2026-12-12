"""Encrypted storage for publishing credentials.

Each platform has two files in ``<config>/publishing/``: ``<platform>.app.bin``
(the app credentials you configure: client ID, client secret, hosting keys)
and ``<platform>.token.bin`` (the account's access and refresh tokens). Both
are encrypted with Windows DPAPI for the current Windows user - the same
mechanism as the YouTube sign-in (``youtube_auth.protect``). Secrets never go
into project files, share packages, logs, URLs or the browser: ``public()``
returns only masked values.
"""
import threading
from pathlib import Path

import youtube_auth

SECRET_KEYS = {"client_secret", "access_token", "refresh_token", "secret_access_key",
               "app_secret", "api_key"}


def mask(value):
    value = str(value or "")
    if not value:
        return ""
    return ("•" * 4) + value[-4:] if len(value) > 8 else "•" * len(value)


class Vault:
    def __init__(self, directory=None):
        self.dir = Path(directory or youtube_auth.config_dir()) / "publishing"
        self.lock = threading.RLock()

    def _path(self, platform, kind):
        return self.dir / f"{platform}.{kind}.bin"

    def read(self, platform, kind):
        with self.lock:
            try:
                return youtube_auth._read_secret(self._path(platform, kind)) or {}
            except (youtube_auth.AuthError, ValueError):
                return {}

    def write(self, platform, kind, value):
        with self.lock:
            youtube_auth._write_secret(self._path(platform, kind), value)

    def update(self, platform, kind, changes):
        """Merge ``changes``; an empty secret value keeps the stored one."""
        with self.lock:
            current = self.read(platform, kind)
            for key, value in changes.items():
                if key in SECRET_KEYS and (value is None or value == ""):
                    continue
                current[key] = value
            self.write(platform, kind, current)
            return current

    def delete(self, platform, kind):
        with self.lock:
            try:
                self._path(platform, kind).unlink()
            except FileNotFoundError:
                pass

    def public(self, platform, kind):
        """The stored values for display: secrets masked."""
        return {k: (mask(v) if k in SECRET_KEYS else v)
                for k, v in self.read(platform, kind).items()}
