"""OAuth helpers: PKCE (S256) and single-use, expiring ``state`` values.

The callback is Studio's own loopback address
(``http://127.0.0.1:<port>/oauth/<platform>/callback``). A callback is
accepted only with a ``state`` this Studio issued for that platform within
the last 10 minutes, and each state works once (CSRF protection).
"""
import base64
import hashlib
import secrets
import threading
import time

FLOW_SECONDS = 600


def pkce_pair():
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


class Flows:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.pending = {}

    def start(self, platform, **data):
        state = secrets.token_urlsafe(24)
        with self.lock:
            now = self.clock()
            self.pending = {k: v for k, v in self.pending.items()
                            if v["expires"] > now}
            self.pending[state] = {"platform": platform, "expires": now + FLOW_SECONDS,
                                   **data}
        return state

    def finish(self, platform, state):
        """The flow's data, once; ValueError for unknown, expired or reused states."""
        with self.lock:
            flow = self.pending.pop(str(state or ""), None)
        if not flow or flow["platform"] != platform:
            raise ValueError("Sign-in response did not match a sign-in started in "
                             "this Studio (state). Start the connection again.")
        if flow["expires"] < self.clock():
            raise ValueError("The sign-in took longer than 10 minutes. Start again.")
        return flow
