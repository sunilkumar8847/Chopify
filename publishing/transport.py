"""HTTP for the publishing adapters, replaceable in tests.

``request`` is the one way adapters reach the network. Tests replace
``default`` with a fake transport (tests/conftest.py blocks the real one), so
no test can reach a real platform or spend API credits.
"""
import youtube_auth
from publishing.base import Transient

default = youtube_auth.http_request


def request(method, url, headers=None, body=None, timeout=120, transport=None):
    """(status, headers, body); network failures become ``Transient``."""
    send = transport or default
    try:
        return send(method, url, headers or {}, body, timeout)
    except OSError as exc:
        raise Transient(f"Network error talking to {url.split('/')[2]}: "
                        f"{exc.__class__.__name__}") from exc


def redact(text, *secrets):
    """``text`` with every given secret replaced (for messages and logs)."""
    text = str(text)
    for secret in secrets:
        if secret and len(str(secret)) >= 6:
            text = text.replace(str(secret), "[redacted]")
    return text
