"""The common adapter interface and error types.

An adapter publishes one job in steps. Every remote ID it obtains (container,
media, publish id...) is saved on the job by ``job_update`` before the next
step, so a restarted Studio resumes from the last confirmed step instead of
uploading or posting again.
"""
import json


class PublishError(Exception):
    """A publishing problem; ``retryable`` only when repeating is known to be safe."""
    retryable = False
    state = "failed"

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class NeedsConfiguration(PublishError):
    state = "needs_configuration"


class NotConnected(PublishError):
    state = "not_connected"


class NeedsApproval(PublishError):
    state = "needs_approval"


class NotEligible(PublishError):
    state = "not_eligible"


class RateLimited(PublishError):
    """The platform said "later". Safe to retry: nothing was created."""
    retryable = True
    state = "rate_limited"


class Transient(PublishError):
    """A network or server error before anything was created. Safe to retry."""
    retryable = True


class UnknownOutcome(PublishError):
    """A request that creates a post was sent but its answer was lost. Never
    retried automatically: it could post twice."""
    state = "needs_attention"


class PublicationUnknown(UnknownOutcome):
    """A publish request reached the provider, but whether the post went out
    could not be established. The job keeps its post ID; only a check of that
    post (or your confirmation that it is not on the account) moves it on."""
    state = "unknown_publication_status"


class TokenExpired(PublishError):
    state = "not_connected"


def body_json(body):
    try:
        data = json.loads((body or b"{}").decode("utf-8") or "{}")
        return data if isinstance(data, dict) else {"data": data}
    except (ValueError, UnicodeDecodeError):
        return {}


class Adapter:
    """Interface every platform implements (see the platform modules)."""
    platform = ""
    name = ""
    mode = "direct"          # "direct", "draft" (TikTok inbox) or "queue" (YouTube)

    def connection(self):
        """{"state", "label", "account", "reason", "mode", "capabilities", ...}"""
        raise NotImplementedError

    def preflight(self, clip, options):
        """Problems that stop publishing, before anything is uploaded."""
        return []

    def run(self, job, job_update, progress):
        """Advance ``job`` to a settled state; returns the final fields."""
        raise NotImplementedError

    def disconnect(self):
        raise NotImplementedError
