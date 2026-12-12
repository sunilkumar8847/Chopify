"""Publishing statuses (connections and jobs) and their labels.

Only ``published`` means the platform confirmed a published post. An uploaded
file, a processed container, a TikTok draft or a local export is never
"published".
"""

# connection states of a platform
NOT_CONNECTED = "not_connected"
NEEDS_CONFIGURATION = "needs_configuration"
NEEDS_APPROVAL = "needs_approval"
NOT_ELIGIBLE = "not_eligible"
CONNECTED = "connected"

CONNECTION_LABELS = {
    NOT_CONNECTED: "Not connected",
    NEEDS_CONFIGURATION: "Needs configuration",
    NEEDS_APPROVAL: "Pending platform approval",
    NOT_ELIGIBLE: "Not eligible for this use",
    CONNECTED: "Connected",
}

# job states
READY = "ready"
QUEUED = "queued"             # handed to Chopify's YouTube upload queue, not started
UPLOADING = "uploading"
PROCESSING = "processing"
PUBLISHED = "published"
FAILED = "failed"
RATE_LIMITED = "rate_limited"
AWAITING_USER = "awaiting_user"
DRAFT_UPLOADED = "draft_uploaded"
NEEDS_ATTENTION = "needs_attention"
# The platform accepted a publish request but Chopify could not confirm the
# result: never failed, never retried into a new post without you.
UNKNOWN_PUBLICATION = "unknown_publication_status"
CANCELLED = "cancelled"

JOB_LABELS = {
    READY: "Ready to publish",
    QUEUED: "Queued",
    UPLOADING: "Uploading",
    PROCESSING: "Processing",
    PUBLISHED: "Published",
    FAILED: "Failed",
    RATE_LIMITED: "Rate limited",
    AWAITING_USER: "Awaiting the creator to complete publishing inside TikTok",
    DRAFT_UPLOADED: "Draft uploaded to TikTok",
    NEEDS_ATTENTION: "Needs attention",
    UNKNOWN_PUBLICATION: "Publication status unknown",
    CANCELLED: "Cancelled",
}
ACTIVE = (READY, QUEUED, UPLOADING, PROCESSING, RATE_LIMITED)      # the worker still owns it
SETTLED = (PUBLISHED, FAILED, NEEDS_ATTENTION, UNKNOWN_PUBLICATION, CANCELLED, DRAFT_UPLOADED,
           AWAITING_USER)
