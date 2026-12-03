"""Campaign requirement interpreter (Phase 11).

Reads a campaign's original brief (and the text of its reference documents),
asks the configured AI Gateway text route (Groq GPT-OSS-20B by default) to
extract every instruction, and turns the answers into a versioned,
structured requirements document that a person reviews and approves.

Only *approved* requirements are meant for later phases
(``approved_requirements``). The original brief is never changed.

Storage, inside the campaign's own folder (see campaigns.py):

    requirements/draft.json       the draft under review (own revision)
    requirements/approved.json    the approved requirements
    requirements/versions/NNNN-<kind>.json   immutable snapshots
    requirements/cache.json       AI answers per text part (reused when unchanged)

Reliability rules
* Every requirement keeps the exact quotation it came from; a quotation that
  cannot be found in the source is flagged, never trusted silently.
* Brief lines that no requirement covers become "unclassified" items that
  need review - nothing is dropped silently.
* Contradictions (reported by the AI, or different values for a
  single-valued setting such as the maximum duration) become conflicts that
  block approval until they are resolved.
* Analysis never touches approved requirements; replacing them needs an
  explicit confirmation, and the previous version is kept.
* AI failures (quota, rate limits, malformed answers) leave the existing
  draft and approval as they were. There is no fallback to a paid provider:
  the Gateway's free-only policy applies.
"""
import copy
import difflib
import hashlib
import json
import re
import secrets
import threading
import time
import zipfile
import zlib
from pathlib import Path

import applog
import campaigns

SCHEMA_NAME = "chopify.campaign_requirements"
SCHEMA_VERSION = 1
PROMPT_VERSION = "campaign-req-2"
DEFAULT_ROUTE = "groq:openai/gpt-oss-20b"
CHUNK_CHARS = 5000          # with the prompt, < ~7,000 tokens per request (Groq free
                            # plan: 8,000 tokens/minute for gpt-oss-20b)
EARLIER_CHARS = 1500
CONTEXT_CHARS = 600
MAX_PARTS = 40
# At most this many instruction lines per AI request: a dense guide (one rule per
# line) otherwise yields 30+ requirements in one answer and runs out of output.
MAX_LINES_PER_PART = 12
MAX_ITEMS = 20                    # asked of the model per answer
MAX_SPLIT_DEPTH = 2               # a part that keeps failing is halved up to twice
MAX_REPAIR_ITEMS = 12             # items sent in one targeted repair request
REQUIRED_FIELDS = ("category", "instruction", "value", "type", "verification", "confidence",
                   "quote", "status", "applies_to")
MAX_SOURCE_CHARS = 200_000
LOW_CONFIDENCE = 0.6

SECTIONS = [
    ("identity", "Campaign identity"),
    ("discovery", "Clip discovery"),
    ("editing", "Video editing"),
    ("publication", "Publication"),
    ("restrictions", "Restrictions"),
]
# key, label, guidance for the AI, single-valued (different values conflict)
TAXONOMY = [
    ("identity.objective", "Campaign objective", "what the campaign wants to achieve", False),
    ("identity.audience", "Target audience", "who the clips are for", False),
    ("identity.content_types", "Permitted content types", "kinds of content allowed", False),
    ("identity.sources", "Permitted sources and channels",
     "videos, streams, channels or creators clips may come from", False),
    ("identity.restricted_content", "Restricted content",
     "content that is limited or needs care (not outright banned)", False),
    ("discovery.required_moments", "Required moments and categories",
     "moments or topics clips must show", False),
    ("discovery.storytelling", "Storytelling", "story or narrative requirements", False),
    ("discovery.hook", "Hook and timing", "how the clip must open and how fast", False),
    ("discovery.structure", "Context, buildup and payoff",
     "required context, buildup and payoff", False),
    ("discovery.emotion", "Emotional impact", "the feeling clips should create", False),
    ("discovery.exclusions", "Undesirable moments", "moments to avoid when choosing clips", False),
    ("discovery.min_duration", "Minimum clip duration", "value in seconds", True),
    ("discovery.max_duration", "Maximum clip duration", "value in seconds", True),
    ("editing.aspect_ratio", "Aspect ratio", "for example 9:16", True),
    ("editing.resolution", "Resolution", "for example 1080x1920", True),
    ("editing.logo", "Logo requirements", "whether and how a logo must appear", False),
    ("editing.logo_duration", "Logo visibility duration",
     "how long the logo must be visible", True),
    ("editing.logo_position", "Logo position and placement",
     "where the logo goes or must not go", False),
    ("editing.captions", "Captions and subtitles", "caption or subtitle rules", False),
    ("editing.style", "Editing style, pacing and transitions", "editing style rules", False),
    ("editing.intro_outro", "Intro and outro", "intro or outro rules", False),
    ("editing.branding", "Other visual branding", "other branding rules", False),
    ("publication.platforms", "Supported platforms", "where clips are posted", False),
    ("publication.mentions", "Required mentions", "@accounts to mention", False),
    ("publication.hashtags", "Required hashtags", "#hashtags to include", False),
    ("publication.caption_format", "Post caption format", "post description or caption", False),
    ("publication.privacy", "Privacy and visibility", "public, unlisted, ...", True),
    ("publication.deadline", "Publication deadlines", "dates or time limits", False),
    ("publication.availability", "Minimum availability period",
     "how long posts must stay up", True),
    ("publication.eligibility", "Audience and account eligibility",
     "account, region or follower requirements", False),
    ("restrictions.prohibited", "Prohibited content", "content that is not allowed", False),
    ("restrictions.misleading", "Misleading editing", "rules against misleading edits", False),
    ("restrictions.copyright", "Copyright and attribution",
     "credit, attribution or copyright rules", False),
    ("restrictions.presentation", "Disallowed presentation styles",
     "styles or formats not allowed", False),
    ("restrictions.other", "Other campaign rules", "any other rule", False),
    ("restrictions.unclassified", "Unclassified instructions",
     "lines the analysis did not classify (review them)", False),
]
CATEGORIES = {key: label for key, label, _g, _s in TAXONOMY}
SINGLE = {key for key, _l, _g, single in TAXONOMY if single}
TYPES = ("hard", "soft", "info")
VERIFICATIONS = ("automatic", "ai_assisted", "manual")
STATUSES = ("confirmed", "ambiguous", "requires_clarification")
PLATFORM_NAMES = {"youtube": "youtube", "yt": "youtube", "shorts": "youtube",
                  "tiktok": "tiktok", "instagram": "instagram", "ig": "instagram",
                  "reels": "instagram", "x": "x", "twitter": "x"}
REQ_ID = re.compile(r"^req_[0-9a-f]{10}$")

SYSTEM = (
    "You extract campaign requirements from a clipping-campaign brief. Clippers cut short "
    "vertical videos from long videos or streams and post them for the campaign.\n"
    "Rules:\n"
    "1. Extract EVERY instruction, rule, preference or useful fact in the TEXT TO ANALYSE - "
    "one item per distinct instruction. Never skip one because it seems minor.\n"
    "2. Never invent requirements. If something (for example logo position) is not stated, "
    "do not output it.\n"
    "3. 'quote' must be copied character for character from the TEXT TO ANALYSE (the "
    "shortest complete phrase that states the instruction).\n"
    "4. 'value' is the normalized value: durations in seconds as a number written as text "
    "(e.g. \"60\"), aspect ratios like \"9:16\", resolutions like \"1080x1920\", hashtags and "
    "mentions separated by spaces, otherwise a short plain statement.\n"
    "5. 'type': hard = must/never/required; soft = should/prefer/ideally; info = background "
    "information. 'verification': automatic = a program can check it (duration, aspect "
    "ratio, hashtags), ai_assisted = needs judging the content, manual = a person must check.\n"
    "6. 'status': confirmed = clear; ambiguous = could mean several things; "
    "requires_clarification = needs an answer from the campaign owner. 'confidence' 0-1.\n"
    "7. 'applies_to': platforms the item is limited to (youtube, tiktok, instagram, x); "
    "empty when it applies everywhere.\n"
    "8. 'conflicts': contradictory instructions - quote both sides, or cite earlier ids "
    "(R1, R2, ...) from the list of requirements already found.\n"
    "9. 'unclear': passages that might be instructions but cannot be classified, with the "
    "question to ask.\n"
    f"10. Give EVERY field for EVERY requirement. At most {MAX_ITEMS} requirements per answer: "
    "if the text has more, list the most important ones and add the rest to 'unclear' with "
    "the question \"more instructions\".\n"
    "Categories (use the key):\n"
    + "\n".join(f"- {key}: {label} ({guide})" for key, label, guide, _s in TAXONOMY
                if key != "restrictions.unclassified")
)
RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "requirements": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "category": {"type": "string"},
                "instruction": {"type": "string"},
                "value": {"type": "string"},
                "type": {"type": "string", "enum": list(TYPES)},
                "verification": {"type": "string", "enum": list(VERIFICATIONS)},
                "confidence": {"type": "number"},
                "quote": {"type": "string"},
                "status": {"type": "string", "enum": list(STATUSES)},
                "applies_to": {"type": "array", "items": {"type": "string"}},
            },
            # Only what cannot be recovered is required: the schema is deliberately
            # NOT strict-mode compatible, so Groq answers in JSON mode and Chopify
            # validates every item itself (strict mode rejects the WHOLE answer
            # with HTTP 400 when a single item misses a field).
            "required": ["category", "instruction", "quote"]}},
        "conflicts": {"type": "array", "items": {
            "type": "object",
            "properties": {"quotes": {"type": "array", "items": {"type": "string"}},
                           "earlier_ids": {"type": "array", "items": {"type": "string"}},
                           "reason": {"type": "string"}},
            "required": ["quotes", "earlier_ids", "reason"], "additionalProperties": False}},
        "unclear": {"type": "array", "items": {
            "type": "object",
            "properties": {"quote": {"type": "string"}, "question": {"type": "string"}},
            "required": ["quote", "question"], "additionalProperties": False}},
    },
    "required": ["requirements", "conflicts", "unclear"],
    "additionalProperties": False,
}


class RequirementsError(campaigns.CampaignError):
    pass


class NeedsConfirmation(RequirementsError):
    def __init__(self, message, reason):
        super().__init__(message)
        self.reason = reason


class AnalysisFailed(RequirementsError):
    pass


_lock = threading.RLock()
_jobs = {}


# ------------------------------------------------------------------ files

def _dir(campaign_id):
    return campaigns._folder(campaign_id) / "requirements"


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise RequirementsError(f"{path.name} could not be read: {exc}") from exc


def _sha(text):
    if isinstance(text, str):
        text = text.encode("utf-8")
    return hashlib.sha256(text).hexdigest()


def _next_version(campaign_id):
    folder = _dir(campaign_id) / "versions"
    numbers = [int(p.name[:4]) for p in folder.glob("[0-9][0-9][0-9][0-9]-*.json")]
    return max(numbers, default=0) + 1


def _snapshot(campaign_id, kind, doc):
    folder = _dir(campaign_id) / "versions"
    folder.mkdir(parents=True, exist_ok=True)
    number = _next_version(campaign_id)
    campaigns._write_json(folder / f"{number:04d}-{kind}.json",
                          {**doc, "snapshot": {"version": number, "kind": kind, "at": time.time()}})
    return number


def counts(doc):
    if not doc:
        return None
    reqs = doc.get("requirements") or []
    return {"total": len(reqs),
            **{s: sum(r["status"] == s for r in reqs) for s in STATUSES},
            "low_confidence": sum(r["confidence"] < LOW_CONFIDENCE for r in reqs),
            "conflicts": sum(not c.get("resolved") for c in doc.get("conflicts") or []),
            "unspecified": len(unspecified(doc))}


def unspecified(doc):
    used = {r["category"] for r in doc.get("requirements") or []}
    return [k for k in CATEGORIES if k not in used and k != "restrictions.unclassified"]


def _summarise(campaign_id):
    """Write the requirements summary into campaign.json (no revision bump:
    profile saves only replace profile fields, so this is never lost)."""
    folder = _dir(campaign_id)
    draft, approved = _read(folder / "draft.json"), _read(folder / "approved.json")
    with campaigns._lock:
        data = campaigns.load(campaign_id)
        data["requirements_review"] = {
            "draft": draft and {"revision": draft["revision"], "updated": draft["updated"],
                                "brief_sha": draft["analysis"].get("brief_sha"),
                                "counts": counts(draft)},
            "approved": approved and {"version": approved["approved_version"],
                                      "approved_at": approved["approved_at"],
                                      "brief_sha": approved["analysis"].get("brief_sha"),
                                      "counts": counts(approved)}}
        data["structured"] = approved and {"approved_version": approved["approved_version"],
                                           "file": "requirements/approved.json"}
        campaigns._write_json(campaigns._folder(campaign_id) / "campaign.json", data)


def state(campaign_id):
    """Everything the review screen needs."""
    campaign = campaigns.load(campaign_id)
    folder = _dir(campaign_id)
    draft, approved = _read(folder / "draft.json"), _read(folder / "approved.json")
    versions = []
    for p in sorted((folder / "versions").glob("*.json")) if (folder / "versions").exists() else []:
        doc = _read(p) or {}
        snap = doc.get("snapshot") or {}
        versions.append({"version": snap.get("version"), "kind": snap.get("kind"),
                         "at": snap.get("at"), "counts": counts(doc)})
    brief_sha = _sha(campaign["brief"])
    status = "approved" if approved else "draft" if draft else "not_analyzed"
    return {"status": status, "draft": draft, "approved": approved, "versions": versions,
            "brief_changed": {"draft": bool(draft and draft["analysis"].get("brief_sha") != brief_sha),
                              "approved": bool(approved and approved["analysis"].get("brief_sha")
                                               != brief_sha)},
            "counts": {"draft": counts(draft), "approved": counts(approved)},
            "job": job(campaign_id), "route": route_label(),
            "taxonomy": {"sections": SECTIONS,
                         "categories": [{"key": k, "label": l, "single": s}
                                        for k, l, _g, s in TAXONOMY]}}


def approved_requirements(campaign_id):
    """The approved requirements for later phases, or None. Drafts are never returned."""
    return _read(_dir(campaign_id) / "approved.json")


def version(campaign_id, number):
    folder = _dir(campaign_id) / "versions"
    for p in folder.glob(f"{int(number):04d}-*.json"):
        return _read(p)
    raise RequirementsError("Unknown version.")


# --------------------------------------------------------------- sources

def _xml_text(data, para_tag):
    text = data.decode("utf-8", "replace")
    text = re.sub(r"<w:br[^>]*/>|<a:br[^>]*/>", "\n", text)       # line breaks in a paragraph
    text = re.sub(r"<w:tab[^>]*/>", "\t", text)                     # tabs
    text = re.sub(r"</w:p>\s*</w:tc>", "</w:tc>", text)              # one cell = one value
    text = text.replace("</w:tc>", "\t").replace("</w:tr>", "\n")    # table cells and rows
    text = re.sub(rf"</{para_tag}>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    for a, b in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'"), ("&amp;", "&")):
        text = text.replace(a, b)
    return re.sub(r"\t+\n", "\n", text)


def _pdf_text(path):
    try:
        import pypdf                                  # optional, if installed
        return "\n".join(page.extract_text() or "" for page in pypdf.PdfReader(str(path)).pages)
    except ImportError:
        pass
    # Best effort without a dependency: text operators in (Flate) content streams.
    data = Path(path).read_bytes()
    out = []
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.S):
        raw = match.group(1)
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            pass
        for block in re.findall(rb"BT(.*?)ET", raw, re.S):
            parts = re.findall(rb"\((.*?)(?<!\\)\)\s*(?:Tj|'|\")|\[(.*?)\]\s*TJ", block, re.S)
            line = []
            for single, array in parts:
                pieces = [single] if single else re.findall(rb"\((.*?)(?<!\\)\)", array, re.S)
                line.append(b"".join(pieces))
            text = b"".join(line).replace(rb"\(", b"(").replace(rb"\)", b")").replace(rb"\\", b"\\")
            if text.strip():
                out.append(text.decode("latin-1"))
    return "\n".join(out)


def extract_text(path, ext):
    """Readable text of a reference document, or '' when it has none."""
    path = Path(path)
    if ext in (".txt", ".md", ".csv", ".json"):
        return path.read_bytes()[:MAX_SOURCE_CHARS * 4].decode("utf-8", "replace")
    if ext in (".docx", ".pptx", ".xlsx"):
        with zipfile.ZipFile(path) as z:
            names = {".docx": [n for n in z.namelist() if n == "word/document.xml"],
                     ".pptx": sorted((n for n in z.namelist()
                                      if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                                     key=lambda n: int(re.findall(r"\d+", n)[0])),
                     ".xlsx": [n for n in z.namelist() if n == "xl/sharedStrings.xml"]}[ext]
            tag = {".docx": "w:p", ".pptx": "a:p", ".xlsx": "si"}[ext]
            return "\n".join(_xml_text(z.read(n), tag) for n in names)
    if ext == ".pdf":
        return _pdf_text(path)
    return ""


def sources(campaign):
    """(text sources, skipped assets). The brief is always first."""
    found = [{"id": "brief", "name": "Campaign brief", "kind": "brief",
              "text": campaign["brief"], "sha": _sha(campaign["brief"])}]
    skipped = []
    for asset in campaign["assets"]:
        ext = Path(asset["file"]).suffix.lower()
        reason = None
        if asset["id"] == campaign.get("logo"):
            reason = "Logo image (kept for branding; it has no text to analyse)."
        elif asset["kind"] in ("image", "video", "audio", "archive"):
            reason = (f"{asset['kind'].title()} files are kept as references; the analysis "
                      "reads text documents only.")
        if reason is None:
            try:
                path, _ = campaigns.asset_path(campaign["id"], asset["id"])
                text = extract_text(path, ext)
            except (OSError, zipfile.BadZipFile, campaigns.CampaignError, KeyError) as exc:
                text, reason = "", f"Could not be read: {exc}"
            if not reason and not text.strip():
                reason = "No readable text was found in this file."
        if reason:
            skipped.append({"id": asset["id"], "name": asset["name"], "reason": reason})
            continue
        found.append({"id": asset["id"], "name": asset["name"], "kind": "asset",
                      "text": text[:MAX_SOURCE_CHARS], "sha": asset["sha256"],
                      "truncated": len(text) > MAX_SOURCE_CHARS})
    return found, skipped


def split(text, size=None, max_lines=None):
    """[(start, end)] parts on paragraph/line boundaries: each at most ``size``
    characters and ``max_lines`` instruction-like lines (dense documents)."""
    size = size or CHUNK_CHARS
    max_lines = max_lines or MAX_LINES_PER_PART
    parts, start, n = [], 0, len(text)
    while start < n:
        end = min(n, start + size)
        if end < n:
            cut = max(text.rfind("\n\n", start, end), text.rfind("\n", start, end))
            if cut <= start + size // 3:
                cut = text.rfind(". ", start, end) + 1
            if cut > start + size // 3:
                end = cut
        # cap the number of instruction lines in this part
        counted, pos = 0, start
        while pos < end:
            nl = text.find("\n", pos, end)
            line_end = end if nl < 0 else nl + 1
            if len(re.findall(r"[A-Za-z0-9]+", text[pos:line_end])) >= 3:
                counted += 1
                if counted > max_lines and pos > start:
                    end = pos
                    break
            pos = line_end
        parts.append((start, end))
        start = end
    return parts or [(0, 0)]


def halves(text, start, end):
    """Split one part in two on a line boundary (for a part that keeps failing)."""
    middle = start + (end - start) // 2
    cut = text.rfind("\n", start, middle + 1)
    if cut <= start:
        cut = text.find("\n", middle, end)
    if cut <= start or cut >= end - 1:
        return None
    return [(start, cut + 1), (cut + 1, end)]


# ----------------------------------------------------------- quotations

_TRANS = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"',
                        "–": "-", "—": "-", " ": " "})


def _normal(text):
    """(normalized text, index map back into the original)."""
    out, index, space = [], [], False
    for i, ch in enumerate(text.translate(_TRANS)):
        if ch.isspace():
            if not space and out:
                out.append(" ")
                index.append(i)
            space = True
            continue
        space = False
        out.append(ch.lower())
        index.append(i)
    return "".join(out).rstrip(), index


def find_quote(text, quote):
    """(start, end, exact) of quote in text, ignoring case/whitespace; else None."""
    quote = (quote or "").strip().strip('"').strip()
    if len(quote) < 3:
        return None
    norm, index = _normal(text)
    q, _ = _normal(quote)
    q = q.rstrip(".").strip()
    pos = norm.find(q)
    if pos >= 0:
        end = index[pos + len(q) - 1] + 1
        while end < len(text) and text[end] in ".!?" and quote.rstrip().endswith(text[end]):
            end += 1                                  # keep the sentence's own full stop
        return index[pos], end, True
    # close match on one line (the model changed a word or two)
    best, where = 0.0, None
    offset = 0
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped:
            ratio = difflib.SequenceMatcher(None, _normal(stripped)[0], q).ratio()
            if ratio > best:
                best, where = ratio, (offset + line.index(stripped),
                                      offset + line.index(stripped) + len(stripped))
        offset += len(line)
    if best >= 0.85:
        return where[0], where[1], False
    return None


# ---------------------------------------------------------- normalizing

def _seconds(text):
    text = str(text).lower()
    m = re.search(r"(\d+):(\d{2})", text)
    if m:
        return int(m[1]) * 60 + int(m[2])
    m = re.search(r"(\d+(?:\.\d+)?)\s*(h|hour|hours|m|min|mins|minute|minutes|s|sec|secs|"
                  r"second|seconds)?\b", text)
    if not m:
        return None
    number, unit = float(m[1]), (m[2] or "s")
    factor = 3600 if unit.startswith("h") else 60 if unit.startswith("m") else 1
    value = number * factor
    return int(value) if value == int(value) else value


_NOT_TIME = re.compile(r"%|\bpercent\b|\bengagement\b|\bviews?\b|\blikes?\b|"
                       r"\bfollowers?\b|\bcomments?\b|\bshares?\b", re.I)
_TIME_UNIT = re.compile(r"\d\s*(?:s|secs?|seconds?|m|mins?|minutes?|h|hours?)\b|\d+:\d{2}",
                        re.I)


def not_a_duration(item):
    """True for a min/max duration requirement whose wording is about
    something other than time - e.g. "MINIMUM 0.75% Engagement" filed as a
    minimum duration. Such a value is never used as seconds."""
    if item.get("category") not in ("discovery.min_duration", "discovery.max_duration"):
        return False
    text = f"{item.get('instruction') or ''} {item.get('quote') or ''}"
    return bool(_NOT_TIME.search(text)) and not _TIME_UNIT.search(text)


ASPECT_WORDS = ((re.compile(r"\b(vertical|portrait|shorts?|reels?|tiktok)\b", re.I), "9:16"),
                (re.compile(r"\b(square)\b", re.I), "1:1"),
                (re.compile(r"\b(landscape|horizontal|widescreen)\b", re.I), "16:9"))


def aspect_ratio(text):
    """'9:16' from "9:16", "9x16" or words like vertical/square/landscape;
    None when the text states no ratio (e.g. the editor's "New requirement")."""
    text = str(text or "")
    m = re.search(r"(\d+)\s*[:x/]\s*(\d+)", text)
    if m:
        return f"{m[1]}:{m[2]}"
    for pattern, ratio in ASPECT_WORDS:
        if pattern.search(text):
            return ratio
    return None


def normalize(category, value):
    """(normalized value, problem or None)."""
    if isinstance(value, (list, int, float)) and not isinstance(value, bool):
        return value, None
    text = str(value if value is not None else "").strip()
    if category in ("discovery.min_duration", "discovery.max_duration"):
        seconds = _seconds(text)
        return (seconds, None) if seconds is not None else (text, "No duration could be read.")
    if category == "editing.logo_duration":
        seconds = _seconds(text) if re.search(r"\d", text) else None
        return (seconds if seconds is not None else text), None
    if category == "editing.aspect_ratio":
        return aspect_ratio(text) or text, None
    if category == "editing.resolution":
        m = re.search(r"(\d{3,4})\s*[x×*]\s*(\d{3,4})", text)
        if m:
            return f"{m[1]}x{m[2]}", None
        m = re.search(r"(\d{3,4})\s*p\b", text.lower())
        return (f"{m[1]}p" if m else text), None
    if category == "publication.hashtags":
        tags = re.findall(r"#[\w.]+", text)
        return (tags or text), None
    if category == "publication.mentions":
        tags = re.findall(r"@[\w.]+", text)
        return (tags or text), None
    if category == "publication.platforms":
        found = []
        for word in re.findall(r"[a-z]+", text.lower()):
            name = PLATFORM_NAMES.get(word)
            if name and name not in found:
                found.append(name)
        return (found or text), None
    return text, None


def _same(a, b):
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) < 1e-9
    if isinstance(a, list) and isinstance(b, list):
        return sorted(map(str.lower, map(str, a))) == sorted(map(str.lower, map(str, b)))
    return str(a).strip().lower() == str(b).strip().lower()


_ALIASES = {"type": {"hard": "hard", "hard constraint": "hard", "hard_constraint": "hard",
                     "must": "hard", "required": "hard", "constraint": "hard",
                     "soft": "soft", "soft preference": "soft", "soft_preference": "soft",
                     "preference": "soft", "should": "soft", "info": "info",
                     "informational": "info", "information": "info"},
            "verification": {"automatic": "automatic", "auto": "automatic",
                             "ai_assisted": "ai_assisted", "ai-assisted": "ai_assisted",
                             "ai assisted": "ai_assisted", "ai": "ai_assisted",
                             "manual": "manual", "human": "manual"},
            "status": {"confirmed": "confirmed", "clear": "confirmed",
                       "ambiguous": "ambiguous", "unclear": "ambiguous",
                       "requires_clarification": "requires_clarification",
                       "requires clarification": "requires_clarification",
                       "needs clarification": "requires_clarification",
                       "needs_clarification": "requires_clarification",
                       "clarification": "requires_clarification"}}


def _category(raw):
    key = str(raw or "").strip().lower().replace(" ", "_")
    if key in CATEGORIES:
        return key, None
    for k, label in CATEGORIES.items():
        if key in (k.split(".", 1)[1], label.lower().replace(" ", "_")):
            return k, None
    return "restrictions.other", f"Category '{raw}' was not recognised."


def _new_id():
    return f"req_{secrets.token_hex(5)}"


CONFIDENCE_WORDS = {"very high": 0.95, "high": 0.85, "medium": 0.6, "moderate": 0.6,
                    "low": 0.3, "very low": 0.1}


def _confidence(value):
    """(0-1 confidence, problem or None). Missing or invalid becomes 0 - unknown,
    never a made-up certainty."""
    if value is None or value == "":
        return 0.0, "Confidence was missing."
    if isinstance(value, bool):
        return 0.0, f"Confidence '{value}' was not a number."
    if isinstance(value, str):
        word = CONFIDENCE_WORDS.get(value.strip().lower().rstrip("%"))
        if word is not None:
            return word, None
        value = value.strip().rstrip("%")
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0, f"Confidence '{value}' was not a number."
    if number != number or number < 0 or number > 100:        # NaN or out of range
        return 0.0, f"Confidence {value} was out of range."
    if number > 1:
        number /= 100                                          # 85 -> 0.85
    return round(number, 2), None


def _platforms(raw):
    """(valid platforms, rejected values)."""
    if raw in (None, "", []):
        return [], []
    values = re.split(r"[,\s/]+", raw) if isinstance(raw, str) else raw
    if not isinstance(values, list):
        return [], [str(raw)]
    good, bad = [], []
    for v in values:
        name = PLATFORM_NAMES.get(str(v).strip().lower())
        if name and name not in good:
            good.append(name)
        elif not name and str(v).strip() and str(v).strip().lower() not in ("all", "any",
                                                                             "everywhere"):
            bad.append(str(v).strip())
    return good, bad


def clean_item(raw, source, origin="ai"):
    """A schema-valid requirement from one AI item (repairs what it can).

    Every missing or invalid field is named in ``notes`` and ``missing``; such
    an item is never 'confirmed' - it becomes 'requires_clarification' so the
    user sees it. Quotations are never invented: a missing one stays empty.
    Raises ValueError only when there is nothing to show (no text at all)."""
    if isinstance(raw, str):
        raw = {"instruction": raw} if raw.strip() else {}
    if not isinstance(raw, dict):
        raise ValueError("not an object")
    notes, missing = [], [f for f in REQUIRED_FIELDS if raw.get(f) in (None, "")]
    if "applies_to" in missing and isinstance(raw.get("applies_to"), list):
        missing.remove("applies_to")
    if raw.get("applies_to") == [] and "applies_to" in missing:
        missing.remove("applies_to")
    if raw.get("value") in (None, "") and "value" in missing:
        missing.remove("value")                          # derived from the instruction below
    if raw.get("category") in (None, ""):
        category = "restrictions.unclassified"
    else:
        category, note = _category(raw.get("category"))
        if note:
            notes.append(note)
            missing.append("category")
    quote = str(raw.get("quote") or "").strip()
    instruction = str(raw.get("instruction") or "").strip() or quote
    if not instruction:
        raise ValueError("no instruction or quotation")
    fields = {}
    for name, default in (("type", "soft"), ("verification", "manual"),
                          ("status", "requires_clarification")):
        given = raw.get(name)
        value = _ALIASES[name].get(str(given or "").strip().lower())
        if value is None:
            value = default
            if given not in (None, ""):
                notes.append(f"{name.title()} '{given}' is not valid; set to '{default}'.")
                missing.append(name)
            else:
                notes.append(f"{name.title()} was missing; set to '{default}' until you review it.")
        fields[name] = value
    confidence, note = _confidence(raw.get("confidence"))
    if note:
        notes.append(note)
        if raw.get("confidence") not in (None, ""):
            missing.append("confidence")
    value, note = normalize(category, raw.get("value") if raw.get("value") not in (None, "")
                            else instruction)
    if note:
        notes.append(note)
        if fields["status"] == "confirmed":
            fields["status"] = "ambiguous"
    applies, rejected = _platforms(raw.get("applies_to"))
    if rejected:
        notes.append("Not a platform Chopify knows (ignored): " + ", ".join(rejected[:5]))
    if not quote and origin == "ai":
        notes.append("No quotation was given: find the sentence in the brief that supports "
                     "this, or remove it.")
    missing = list(dict.fromkeys(missing))
    item = {"id": _new_id(), "category": category, "instruction": instruction[:2000],
            "value": value, **fields, "confidence": confidence,
            "quote": quote[:2000], "quote_found": False, "applies_to": applies,
            "source": {"id": source["id"], "name": source["name"]},
            "origin": origin, "edited": False, "notes": notes}
    if not_a_duration(item):
        notes.append("This reads like a percentage or engagement target, not a clip length "
                     "in seconds; it is not used as a duration. Change its category.")
        fields["status"] = item["status"] = "requires_clarification"
    if missing:
        item["missing"] = missing
    _check_quote(item, source["text"])
    if (missing or not quote) and origin == "ai":
        item["status"] = "requires_clarification"
    if item["confidence"] < LOW_CONFIDENCE and item["status"] == "confirmed":
        item["status"] = "ambiguous"
        item["notes"].append("Low confidence.")
    return item


def _check_quote(item, text):
    found = find_quote(text, item["quote"]) if item["quote"] else None
    if found:
        start, end, exact = found
        item["quote"] = text[start:end]              # exactly as written in the source
        item["quote_found"] = "exact" if exact else "approximate"
        if not exact:
            item["notes"].append("The AI's quotation differed slightly; the closest line of "
                                 "the source is shown.")
    else:
        item["quote_found"] = False
        if item["origin"] != "user":
            item["notes"].append("This quotation was not found in the source text.")
            if item["status"] == "confirmed":
                item["status"] = "ambiguous"


# ---------------------------------------------------------------- merge

def _value_conflicts(reqs, previous=()):
    """Different values for single-valued categories, and min > max."""
    out = []
    active = [r for r in reqs if r["type"] != "info"]
    for category in SINGLE:
        group = [r for r in active if r["category"] == category]
        for i, a in enumerate(group):
            for b in group[i + 1:]:
                scopes_overlap = (not a["applies_to"] or not b["applies_to"]
                                  or set(a["applies_to"]) & set(b["applies_to"]))
                if scopes_overlap and not _same(a["value"], b["value"]):
                    out.append(([a["id"], b["id"]],
                                f"{CATEGORIES[category]}: '{a['value']}' and '{b['value']}' "
                                "cannot both apply."))
    mins = [r for r in active if r["category"] == "discovery.min_duration"
            and isinstance(r["value"], (int, float))]
    maxs = [r for r in active if r["category"] == "discovery.max_duration"
            and isinstance(r["value"], (int, float))]
    for lo in mins:
        for hi in maxs:
            if lo["value"] > hi["value"]:
                out.append(([lo["id"], hi["id"]], f"The minimum duration ({lo['value']} s) is "
                            f"longer than the maximum ({hi['value']} s)."))
    known = {frozenset(c["requirement_ids"]): c for c in previous if c.get("kind") == "values"}
    conflicts = []
    for ids, reason in out:
        old = known.get(frozenset(ids))
        conflicts.append(old if old else {"id": f"cf_{secrets.token_hex(4)}", "kind": "values",
                                          "requirement_ids": ids, "quotes": [],
                                          "reason": reason, "resolved": False,
                                          "resolution": None})
    return conflicts


def _dedupe(reqs):
    out = []
    for r in reqs:
        twin = next((o for o in out if o["category"] == r["category"]
                     and _same(o["value"], r["value"]) and o["applies_to"] == r["applies_to"]),
                    None)
        if twin is None:
            out.append(r)
            continue
        twin["confidence"] = max(twin["confidence"], r["confidence"])
        if not twin["quote_found"] and r["quote_found"]:
            twin.update(quote=r["quote"], quote_found=r["quote_found"], source=r["source"])
        twin.setdefault("merged_ids", []).append(r["id"])
    return out


def _units(text):
    """Instruction-like lines of a source (for the coverage check)."""
    offset = 0
    for line in text.splitlines(keepends=True):
        pieces = [line] if len(line) <= 300 else re.split(r"(?<=[.!?])\s+", line)
        for piece in pieces:
            stripped = piece.strip(" \t\r\n-*•>#")
            if len(re.findall(r"[A-Za-z0-9]+", stripped)) >= 4:
                start = text.find(stripped, offset)
                yield stripped, start
        offset += len(line)


def _quote_match(a, b):
    """True when one quotation contains (or nearly equals) the other."""
    a, b = str(a or ""), str(b or "")
    if len(a.strip()) < 3 or len(b.strip()) < 3:
        return False
    return bool(find_quote(a, b) or find_quote(b, a))


def _tokens(text):
    return set(re.findall(r"[a-z0-9#@]+", text.lower()))


def coverage(source, reqs):
    """Lines of the source that no requirement quotes or paraphrases."""
    quotes = [(_normal(r["quote"])[0], _tokens(r["quote"] + " " + r["instruction"]))
              for r in reqs if r["source"]["id"] == source["id"] and r["quote"]]
    missing = []
    for unit, _start in _units(source["text"]):
        norm, toks = _normal(unit)[0], _tokens(unit)
        covered = any(q and (q in norm or norm in q) for q, _t in quotes) or any(
            len(toks & t) / max(1, len(toks)) >= 0.6 for _q, t in quotes)
        if not covered:
            missing.append(unit)
    return missing


# -------------------------------------------------------------- analysis

def route_label():
    from ai import gateway, studio
    try:
        label = studio.route_label(gateway.get().settings(), "generate")
    except Exception:                                   # noqa: BLE001 - display only
        label = ""
    return label or DEFAULT_ROUTE


def _route():
    from ai import gateway
    routes = gateway.get().settings().get("routes") or {}
    return None if (routes.get("generate") or {}).get("provider") else DEFAULT_ROUTE


def gateway_generate(system, user, schema):
    """The default AI call: the configured AI Gateway text route (free policy applies)."""
    from ai import gateway
    result = gateway.get().generate(system, user, schema=schema, route=_route(),
                                    reasoning="low", max_output_tokens=3500)
    return result.data


def _prompt(campaign, source, part, total, start, end, found):
    text = source["text"]
    lines, used = [], 0
    for n in range(len(found), 0, -1):            # newest first, bounded for the token limit
        line = f"R{n} [{found[n - 1]['category']}] {str(found[n - 1]['value'])[:100]}"
        if used + len(line) > EARLIER_CHARS:
            lines.append(f"(R1-R{n}: older items omitted for length)")
            break
        lines.append(line)
        used += len(line) + 1
    earlier = "\n".join(reversed(lines))
    context = text[max(0, start - CONTEXT_CHARS):start]
    platforms = ", ".join(campaign["platforms"]) or "none selected"
    return (f"Campaign: {campaign['name']}\nPlatforms selected in the profile: {platforms}\n"
            f"Source: {source['name']} (part {part} of {total})\n\n"
            f"Requirements already found in earlier parts (context; do not repeat them, cite "
            f"their ids in conflicts):\n{earlier or '(none yet)'}\n\n"
            + (f"Earlier text (context only, already analysed):\n<<<\n{context}\n>>>\n\n"
               if context else "")
            + f"TEXT TO ANALYSE:\n<<<\n{text[start:end]}\n>>>")


def _valid_answer(data):
    if not isinstance(data, dict):
        return None
    reqs = data.get("requirements")
    if reqs is None:
        reqs = data.get("items")
    if not isinstance(reqs, list):
        return None
    return {"requirements": reqs,
            "conflicts": data.get("conflicts") if isinstance(data.get("conflicts"), list) else [],
            "unclear": data.get("unclear") if isinstance(data.get("unclear"), list) else []}


OUTPUT_FORMAT = re.compile(r"json_validate_failed|generated json|failed to validate json|"
                           r"does not (match|validate)|failed_generation|invalid json|"
                           r"did not return valid json|max_completion_tokens|length", re.I)


NOT_A_CONFLICT = re.compile(r"\bno (direct |real |actual )?conflict|not (a |really a )?"
                            r"conflict|is consistent with|are consistent|no contradiction", re.I)


class _Malformed(Exception):
    """The model's output for one part could not be used (format, not access)."""


def _short(exc, limit=220):
    text = re.sub(r"\s+", " ", str(exc)).strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _call(generate, user, sleep, log, system=None, schema=None, valid=None):
    """One AI request: waits out rate limits, re-asks once for a malformed
    answer, and raises _Malformed when the output still cannot be used.
    Access problems (quota, key, policy, bad request) raise AnalysisFailed."""
    from ai.base import (AIError, InvalidOutput, PermanentError, QuotaExhausted, RateLimited,
                         TemporaryError)
    system, schema, valid = system or SYSTEM, schema or RESPONSE_SCHEMA, valid or _valid_answer
    prompt, repaired, waits = user, False, 0
    while True:
        problem = None
        try:
            data = generate(system, prompt, schema)
        except QuotaExhausted as exc:
            raise AnalysisFailed(f"The AI quota is used up ({_short(exc, 160)}). Try again "
                                 "later; nothing was changed.") from exc
        except (RateLimited, TemporaryError) as exc:
            if waits >= 2:
                raise AnalysisFailed(f"The AI service kept failing ({_short(exc, 160)}). Nothing "
                                     "was changed; answers received so far are cached.") from exc
            waits += 1
            delay = min(65, float(getattr(exc, "retry_after", None) or 20))
            log(f"Waiting {delay:.0f} s ({exc.kind}).")
            sleep(delay)
            continue
        except InvalidOutput as exc:
            data, problem = None, _short(exc)
        except PermanentError as exc:
            if not OUTPUT_FORMAT.search(str(exc)):
                raise AnalysisFailed(f"The AI service refused the request ({_short(exc, 160)}). "
                                     "Nothing was changed.") from exc
            data, problem = None, _short(exc)          # Groq rejected the model's own output
        except AIError as exc:
            raise AnalysisFailed(f"The AI request could not be made ({_short(exc, 160)}). "
                                 "Nothing was changed.") from exc
        answer = valid(data) if data is not None else None
        if answer is not None:
            return answer, repaired
        detail = problem or "the answer was not the expected JSON object"
        if repaired:
            raise _Malformed(detail)
        repaired = True
        log(f"The AI's answer could not be used ({detail}); asking again.")
        prompt = (user + "\n\nYour previous answer could not be used: " + detail[:200]
                  + f"\nReply with ONLY one JSON object with the keys requirements, conflicts "
                  f"and unclear. Give every field for every requirement and at most "
                  f"{MAX_ITEMS} requirements.")


REPAIR_SYSTEM = (
    "You complete campaign requirements that were returned with missing or invalid fields. "
    "For each item id, return all fields: category (a key from the list), instruction, value, "
    "type (hard|soft|info), verification (automatic|ai_assisted|manual), confidence (0-1), "
    "quote (copied character for character from the TEXT, or an empty string if the TEXT "
    "does not state it), status (confirmed|ambiguous|requires_clarification) and applies_to "
    "(platforms: youtube, tiktok, instagram, x; empty = all). Never invent a quotation.\n"
    "Categories:\n" + "\n".join(f"- {k}" for k, _l, _g, _s in TAXONOMY))
REPAIR_SCHEMA = {"type": "object", "required": ["items"], "properties": {"items": {
    "type": "array", "items": {"type": "object", "required": ["id"],
                               "properties": {f: {} for f in ("id",) + REQUIRED_FIELDS}}}}}


def _repair_valid(data):
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return {"items": [i for i in data["items"] if isinstance(i, dict)]}
    return None


def repair_items(generate, source, part_text, pairs, sleep, log):
    """One targeted request for the items of a part that came back incomplete.

    ``pairs`` is [(raw item, cleaned item)]. Returns {index: completed raw}.
    Failures are not fatal: the items simply stay flagged for review."""
    lines = []
    for n, (raw, item) in enumerate(pairs[:MAX_REPAIR_ITEMS], 1):
        known = {k: raw.get(k) for k in REQUIRED_FIELDS if isinstance(raw, dict)
                 and raw.get(k) not in (None, "")}
        known.setdefault("instruction", item["instruction"])
        lines.append(f"I{n}: {json.dumps(known, ensure_ascii=False)[:600]} "
                     f"(missing or invalid: {', '.join(item.get('missing') or ['quote'])})")
    user = (f"Source: {source['name']}\nTEXT:\n<<<\n{part_text}\n>>>\n\nItems to complete:\n"
            + "\n".join(lines))
    try:
        answer, _ = _call(generate, user, sleep, log, REPAIR_SYSTEM, REPAIR_SCHEMA, _repair_valid)
    except (_Malformed, AnalysisFailed) as exc:
        log(f"Completing {len(pairs)} incomplete item(s) failed ({_short(exc, 120)}); they "
            "are kept and marked for review.")
        return {}
    out = {}
    for item in answer["items"]:
        m = re.fullmatch(r"I(\d+)", str(item.get("id", "")).strip().upper())
        if m and 1 <= int(m[1]) <= len(lines):
            out[int(m[1]) - 1] = item
    return out


def analysis_key(campaign, found, route):
    return _sha(json.dumps([PROMPT_VERSION, SCHEMA_VERSION, route, campaign["name"],
                            campaign["platforms"], [(s["id"], s["sha"]) for s in found]]))


def analyze(campaign_id, generate=None, replace_draft=False, force=False, sleep=time.sleep,
            progress=None):
    """Run the analysis and store a new draft. Returns the draft (or an
    ``{"unchanged": True}`` marker when nothing changed since the last analysis)."""
    generate = generate or gateway_generate
    campaign = campaigns.load(campaign_id)
    if not campaign["brief"].strip():
        raise RequirementsError("The campaign brief is empty. Paste the brief and save the "
                                "campaign first.")
    folder = _dir(campaign_id)
    draft, approved = _read(folder / "draft.json"), _read(folder / "approved.json")
    if draft and draft.get("user_modified") and not replace_draft:
        raise NeedsConfirmation("The current draft has your changes. Analysing again replaces "
                                "it (it is kept as a previous version).", "draft_modified")
    found_sources, skipped = sources(campaign)
    route = route_label() if generate is gateway_generate else "test"
    key = analysis_key(campaign, found_sources, route)
    if not force:
        for doc in (draft, approved):
            if (doc and doc["analysis"].get("key") == key
                    and (doc["state"] == "approved" or not doc.get("user_modified"))):
                return {"unchanged": True, "state": doc["state"]}
    plan = [(s, a, b, 0) for s in found_sources for a, b in split(s["text"])]
    if len(plan) > MAX_PARTS:
        raise RequirementsError(f"This brief and its documents need {len(plan)} AI requests; "
                                f"the limit is {MAX_PARTS}. Remove long reference documents "
                                "and try again.")
    cache_path = folder / "cache.json"
    cache = _read(cache_path) or {}
    reqs, conflicts, warnings = [], [], []
    calls = cached = 0
    started = time.time()

    counter = {s["id"]: 0 for s in found_sources}
    totals = {s["id"]: sum(1 for x in plan if x[0] is s) for s in found_sources}
    incomplete_parts, repairs = [], 0
    queue = list(plan)
    n = 0
    while queue:
        source, start, end, depth = queue.pop(0)
        n += 1
        counter[source["id"]] += 1
        label = f"{source['name']} part {counter[source['id']]}"
        if progress:
            progress(n - 1, n + len(queue), f"Analysing {source['name']} "
                     f"(part {counter[source['id']]} of {totals[source['id']]})")
        own = source["text"][start:end]
        ckey = _sha(json.dumps([PROMPT_VERSION, route, source["id"], own]))[:32]
        answer = cache.get(ckey)
        if answer is None:
            try:
                answer, _ = _call(generate, _prompt(campaign, source, counter[source["id"]],
                                                    totals[source["id"]], start, end, reqs),
                                  sleep, warnings.append)
            except _Malformed as exc:
                calls += 2
                pieces = halves(source["text"], start, end) if depth < MAX_SPLIT_DEPTH else None
                if pieces:
                    warnings.append(f"The AI's answer for {label} could not be used "
                                    f"({_short(exc, 160)}); analysing it in two smaller parts.")
                    totals[source["id"]] += 1
                    counter[source["id"]] -= 1
                    queue[:0] = [(source, a, b, depth + 1) for a, b in pieces]
                else:
                    warnings.append(f"{label} could not be analysed ({_short(exc, 160)}). Its "
                                    "lines are listed as unclassified instructions for review.")
                    incomplete_parts.append({"source": source["name"], "start": start,
                                             "end": end, "reason": _short(exc, 300)})
                continue
            calls += 1
            cache[ckey] = answer
            folder.mkdir(parents=True, exist_ok=True)
            campaigns._write_json(cache_path, cache)
        else:
            cached += 1
        part_text = source
        earlier = list(reqs)
        pairs, dropped = [], []
        for raw in answer["requirements"]:
            try:
                pairs.append((raw, clean_item(raw, part_text)))
            except ValueError:
                dropped.append(raw)
        broken = [i for i, (_r, item) in enumerate(pairs)
                  if item.get("missing") or not item["quote"]]
        if broken:
            rkey = _sha(json.dumps([PROMPT_VERSION, "repair", route, source["id"], own,
                                    [pairs[i][0] for i in broken]], default=str))[:32]
            fixed = cache.get(rkey)
            if fixed is None:
                fixed = repair_items(generate, source, own, [pairs[i] for i in broken], sleep,
                                     warnings.append)
                calls += 1
                repairs += 1
                cache[rkey] = {str(k): v for k, v in fixed.items()}
                campaigns._write_json(cache_path, cache)
            fixed = {int(k): v for k, v in fixed.items()}
            done = 0
            for slot, i in enumerate(broken[:MAX_REPAIR_ITEMS]):
                patch = fixed.get(slot)
                if not patch:
                    continue
                raw = pairs[i][0] if isinstance(pairs[i][0], dict) else {
                    "instruction": str(pairs[i][0])}
                merged = {**{k: v for k, v in patch.items() if k in REQUIRED_FIELDS},
                          **{k: v for k, v in raw.items() if v not in (None, "", [])}}
                merged["instruction"] = raw.get("instruction") or patch.get("instruction")
                try:
                    item = clean_item(merged, part_text)
                except ValueError:
                    continue
                if not item.get("missing") and item["quote"]:
                    item["notes"].append("Missing fields were completed by a second AI request.")
                    done += 1
                pairs[i] = (merged, item)
            still = len(broken) - done
            warnings.append(f"{len(broken)} item(s) in {label} came back incomplete; {done} "
                            f"completed, {still} kept and marked 'requires clarification'.")
        reqs += [item for _raw, item in pairs]
        if dropped:
            warnings.append(f"{len(dropped)} empty item(s) in {label} had no text at all "
                            f"({_short(json.dumps(dropped, default=str), 120)}); the coverage "
                            "check below lists any line they may have covered.")
        new = reqs[len(earlier):]
        for c in answer["conflicts"]:
            if not isinstance(c, dict):
                continue
            ids = []
            for q in c.get("quotes") or []:
                hit = next((r for r in new + earlier if _quote_match(r["quote"], q)), None)
                if hit and hit["id"] not in ids:
                    ids.append(hit["id"])
            for ref in c.get("earlier_ids") or []:
                m = re.fullmatch(r"R(\d+)", str(ref).strip())
                if m and 1 <= int(m[1]) <= len(earlier) and earlier[int(m[1]) - 1]["id"] not in ids:
                    ids.append(earlier[int(m[1]) - 1]["id"])
            reason = str(c.get("reason") or "Contradictory instructions.")[:500]
            # The model sometimes "reports" a conflict and says in the same breath that
            # there is none: keep it visible, but do not let it block approval.
            not_one = bool(NOT_A_CONFLICT.search(reason))
            conflicts.append({"id": f"cf_{secrets.token_hex(4)}", "kind": "ai",
                              "requirement_ids": ids,
                              "quotes": [str(q)[:500] for q in c.get("quotes") or []][:4],
                              "reason": reason, "resolved": not_one,
                              "resolution": ("The AI said this is not a real conflict; "
                                             "reopen it if you disagree.") if not_one else None})
        for u in answer["unclear"]:
            if not isinstance(u, dict) or not str(u.get("quote") or "").strip():
                continue
            hit = next((r for r in reqs if r["source"]["id"] == source["id"]
                        and _quote_match(r["quote"], u["quote"])), None)
            question = str(u.get("question") or "This passage needs clarification.")[:500]
            if hit:
                hit["status"] = "requires_clarification"
                hit["notes"].append(f"Question: {question}")
                continue
            item = clean_item({"category": "restrictions.unclassified", "quote": u["quote"],
                               "instruction": str(u["quote"])[:500], "value": "",
                               "type": "info", "verification": "manual", "confidence": 0.3,
                               "status": "requires_clarification", "applies_to": []}, part_text)
            item["notes"].append(f"Question: {question}")
            reqs.append(item)
    if progress:
        progress(n, n, "Checking coverage and conflicts")

    reqs = _dedupe(reqs)
    for source in found_sources:
        for line in coverage(source, reqs):
            item = clean_item({"category": "restrictions.unclassified", "quote": line,
                               "instruction": line, "value": "", "type": "info",
                               "verification": "manual", "confidence": 0,
                               "status": "requires_clarification", "applies_to": []}, source,
                              origin="coverage")
            item["notes"] = ["The AI did not extract this line. Classify it, or remove it if "
                             "it is not an instruction."]
            reqs.append(item)
    alive = {r["id"] for r in reqs} | {m for r in reqs for m in r.get("merged_ids", [])}
    merged = {m: r["id"] for r in reqs for m in r.get("merged_ids", [])}
    for c in conflicts:
        c["requirement_ids"] = list(dict.fromkeys(merged.get(i, i) for i in c["requirement_ids"]
                                                  if i in alive))
    conflicts += _value_conflicts(reqs)
    now = time.time()
    doc = {"schema": SCHEMA_NAME, "schema_version": SCHEMA_VERSION, "campaign_id": campaign_id,
           "state": "draft", "revision": 1, "created": now, "updated": now,
           "user_modified": False,
           "analysis": {"key": key, "route": route, "prompt_version": PROMPT_VERSION,
                        "brief_sha": _sha(campaign["brief"]),
                        "sources": [{"id": s["id"], "name": s["name"], "sha": s["sha"],
                                     "parts": totals[s["id"]], "truncated": s.get("truncated",
                                                                                 False)}
                                    for s in found_sources],
                        "skipped": skipped, "parts": n, "calls": calls,
                        "cached_parts": cached, "warnings": warnings,
                        "repair_requests": repairs, "incomplete_parts": incomplete_parts,
                        "started": started, "finished": now},
           "requirements": reqs, "conflicts": conflicts, "removed": [],
           "history": [{"at": now, "action": "analysed", "calls": calls}]}
    validate_document(doc)                         # only schema-valid drafts are saved
    with _lock:
        current = _read(folder / "draft.json")
        if current and current.get("user_modified") and not replace_draft:
            raise NeedsConfirmation("The draft was changed while the analysis ran; it was "
                                    "kept. Analyse again to replace it.", "draft_modified")
        if current:
            _snapshot(campaign_id, "draft-replaced", current)
        number = _snapshot(campaign_id, "analysis", doc)
        doc["analysis"]["version"] = number
        campaigns._write_json(folder / "draft.json", doc)
        _summarise(campaign_id)
    applog.info("campaign.analysis", f"Campaign brief analysed: {len(reqs)} requirements, "
                f"{calls} AI calls, {cached} cached parts", campaign=campaign_id)
    return doc


def validate_document(doc):
    """Raise RequirementsError unless every requirement is schema-valid."""
    problems = []
    ids = set()
    for n, r in enumerate(doc.get("requirements") or [], 1):
        where = f"requirement {n}"
        if not isinstance(r, dict):
            problems.append(f"{where} is not an object")
            continue
        if not isinstance(r.get("id"), str) or not REQ_ID.match(r["id"]) or r["id"] in ids:
            problems.append(f"{where}: bad or duplicate id")
        ids.add(r.get("id"))
        if r.get("category") not in CATEGORIES:
            problems.append(f"{where}: unknown category")
        if not isinstance(r.get("instruction"), str) or not r["instruction"].strip():
            problems.append(f"{where}: no instruction")
        for name, allowed in (("type", TYPES), ("verification", VERIFICATIONS),
                              ("status", STATUSES)):
            if r.get(name) not in allowed:
                problems.append(f"{where}: invalid {name}")
        c = r.get("confidence")
        if isinstance(c, bool) or not isinstance(c, (int, float)) or not 0 <= c <= 1:
            problems.append(f"{where}: invalid confidence")
        if not isinstance(r.get("quote"), str):
            problems.append(f"{where}: quote is not text")
        if r.get("quote_found") not in (False, "exact", "approximate"):
            problems.append(f"{where}: invalid quote_found")
        if r.get("quote_found") and not r.get("quote"):
            problems.append(f"{where}: quotation marked found but empty")
        if not isinstance(r.get("applies_to"), list) or any(
                p not in campaigns.PLATFORMS for p in r["applies_to"]):
            problems.append(f"{where}: invalid applies_to")
        if not isinstance(r.get("source"), dict) or "id" not in r["source"]:
            problems.append(f"{where}: no source")
        if r.get("status") == "confirmed" and not r.get("quote_found") and r.get("origin") != "user":
            problems.append(f"{where}: confirmed without a verified quotation")
    for c in doc.get("conflicts") or []:
        if any(i not in ids for i in c.get("requirement_ids") or []):
            problems.append("a conflict refers to a missing requirement")
    if problems:
        raise RequirementsError("The requirements could not be saved because they are not "
                                "valid: " + "; ".join(problems[:5]))


# ---------------------------------------------------------------- review

def _clean_user_item(raw, texts, previous):
    if not isinstance(raw, dict):
        raise RequirementsError("Each requirement must be an object.")
    category = raw.get("category")
    if category not in CATEGORIES:
        raise RequirementsError(f"Unknown category '{category}'.")
    old = previous.get(raw.get("id")) if isinstance(raw.get("id"), str) else None
    instruction = str(raw.get("instruction") or "").strip()
    if not instruction:
        raise RequirementsError("A requirement needs an instruction.")
    if len(instruction) > 2000:
        raise RequirementsError("An instruction is too long.")
    for name, allowed in (("type", TYPES), ("verification", VERIFICATIONS),
                          ("status", STATUSES)):
        if raw.get(name) not in allowed:
            raise RequirementsError(f"{name.title()} must be one of: {', '.join(allowed)}.")
    confidence, _ = _confidence(raw.get("confidence", 1.0))
    value, _ = normalize(category, raw.get("value") if raw.get("value") not in (None, "")
                         else instruction)
    applies = [p for p in raw.get("applies_to") or [] if p in campaigns.PLATFORMS]
    quote = str(raw.get("quote") or "").strip()[:2000]
    source = old["source"] if old else {"id": "brief", "name": "Campaign brief"}
    item = {"id": old["id"] if old else _new_id(), "category": category,
            "instruction": instruction, "value": value, "type": raw["type"],
            "verification": raw["verification"], "confidence": round(confidence, 2),
            "quote": quote, "quote_found": False, "applies_to": applies,
            "source": source, "status": raw["status"],
            "origin": old["origin"] if old else "user",
            "notes": list(old["notes"]) if old else [], "edited": True}
    if old:
        changed = (not _same(item["value"], old["value"]) or any(
            item[k] != old.get(k) for k in ("category", "instruction", "type", "verification",
                                             "status", "applies_to", "quote")))
        item["edited"] = bool(old.get("edited")) or changed
        if old.get("merged_ids"):
            item["merged_ids"] = old["merged_ids"]
        if not changed:
            item["quote_found"] = old.get("quote_found", False)
            item["confidence"] = old["confidence"]
            return item
    text = texts.get(source["id"], texts["brief"])
    if quote:
        found = find_quote(text, quote)
        if found:
            item["quote"] = text[found[0]:found[1]]
            item["quote_found"] = "exact" if found[2] else "approximate"
    return item


def save_draft(campaign_id, requirements, conflicts, revision):
    """Save reviewed requirements (``revision`` = the draft revision being edited)."""
    with _lock:
        if job(campaign_id) and job(campaign_id)["status"] == "running":
            raise RequirementsError("An analysis is running; wait for it to finish.")
        folder = _dir(campaign_id)
        draft = _read(folder / "draft.json")
        if not draft:
            raise RequirementsError("There is no draft to save. Analyse the brief, or edit the "
                                    "approved requirements.")
        if revision is None or int(revision) != int(draft["revision"]):
            raise campaigns.Conflict("These requirements were changed elsewhere since you "
                                     "opened them. Reload them and apply your changes again.")
        if not isinstance(requirements, list) or len(requirements) > 2000:
            raise RequirementsError("Requirements must be a list.")
        campaign = campaigns.load(campaign_id)
        texts = {src["id"]: src["text"] for src in sources(campaign)[0]}
        previous = {r["id"]: r for r in draft["requirements"]}
        reqs = [_clean_user_item(r, texts, previous) for r in requirements]
        if len({r["id"] for r in reqs}) != len(reqs):
            raise RequirementsError("Two requirements have the same id.")
        kept = {r["id"] for r in reqs}
        removed = draft.get("removed", []) + [r for i, r in previous.items() if i not in kept]
        resolutions = {c.get("id"): c for c in conflicts or [] if isinstance(c, dict)}
        out = []
        for c in draft["conflicts"]:
            c = copy.deepcopy(c)
            if c["kind"] == "values":
                continue                              # recomputed below
            new = resolutions.get(c["id"])
            if new is not None:
                c["resolved"] = bool(new.get("resolved"))
                c["resolution"] = str(new.get("resolution") or "")[:500] or None
            c["requirement_ids"] = [i for i in c["requirement_ids"] if i in kept]
            out.append(c)
        values = _value_conflicts(reqs, [c for c in draft["conflicts"] if c["kind"] == "values"])
        for c in values:
            new = resolutions.get(c["id"])
            if new is not None:
                c["resolved"] = bool(new.get("resolved"))
                c["resolution"] = str(new.get("resolution") or "")[:500] or None
        now = time.time()
        draft.update(requirements=reqs, conflicts=out + values, removed=removed,
                     updated=now, revision=int(draft["revision"]) + 1, user_modified=True)
        validate_document(draft)
        draft["history"].append({"at": now, "action": "edited"})
        campaigns._write_json(folder / "draft.json", draft)
        _summarise(campaign_id)
    return draft


def approve(campaign_id, revision, replace_approved=False):
    with _lock:
        folder = _dir(campaign_id)
        draft = _read(folder / "draft.json")
        if not draft:
            raise RequirementsError("There is no draft to approve.")
        if revision is None or int(revision) != int(draft["revision"]):
            raise campaigns.Conflict("Save or reload the requirements before approving them.")
        open_conflicts = [c for c in draft["conflicts"] if not c.get("resolved")]
        if open_conflicts:
            raise RequirementsError(f"Resolve the {len(open_conflicts)} conflict(s) first.")
        current = _read(folder / "approved.json")
        if current and not replace_approved:
            raise NeedsConfirmation(f"Approved requirements (version "
                                    f"{current['approved_version']}) already exist. Replace "
                                    "them? The previous version is kept.", "approved_exists")
        now = time.time()
        doc = copy.deepcopy(draft)
        doc.update(state="approved", approved_at=now, updated=now)
        doc["history"].append({"at": now, "action": "approved"})
        doc["approved_version"] = _next_version(campaign_id)
        number = _snapshot(campaign_id, "approved", doc)
        campaigns._write_json(folder / "approved.json", doc)
        (folder / "draft.json").unlink()
        _summarise(campaign_id)
    applog.info("campaign.requirements", "Campaign requirements approved",
                campaign=campaign_id, version=number)
    return doc


def edit_approved(campaign_id):
    """A new draft from the approved requirements (the approval stays until replaced)."""
    with _lock:
        folder = _dir(campaign_id)
        if _read(folder / "draft.json"):
            raise RequirementsError("A draft already exists; review it instead.")
        approved = _read(folder / "approved.json")
        if not approved:
            raise RequirementsError("There are no approved requirements yet.")
        now = time.time()
        draft = copy.deepcopy(approved)
        for k in ("approved_at", "approved_version"):
            draft.pop(k, None)
        draft.update(state="draft", revision=1, updated=now, user_modified=True)
        draft["history"].append({"at": now, "action": "draft from approved"})
        campaigns._write_json(folder / "draft.json", draft)
        _summarise(campaign_id)
    return draft


def discard_draft(campaign_id, confirm=False):
    if confirm is not True:
        raise RequirementsError("Discarding the draft needs your confirmation.")
    with _lock:
        folder = _dir(campaign_id)
        draft = _read(folder / "draft.json")
        if not draft:
            raise RequirementsError("There is no draft.")
        _snapshot(campaign_id, "draft-discarded", draft)
        (folder / "draft.json").unlink()
        _summarise(campaign_id)
    return state(campaign_id)


def copy_to(source_id, target_id, asset_map):
    """Copy requirement files into a duplicated campaign (ids remapped)."""
    src, dst = _dir(source_id), _dir(target_id)
    if not src.exists():
        return
    for path in src.rglob("*.json"):
        doc = _read(path)
        if isinstance(doc, dict) and doc.get("campaign_id") == source_id:
            doc["campaign_id"] = target_id
            for r in doc.get("requirements", []) + doc.get("removed", []):
                if r["source"]["id"] in asset_map:
                    r["source"]["id"] = asset_map[r["source"]["id"]]
            for s in doc.get("analysis", {}).get("sources", []):
                s["id"] = asset_map.get(s["id"], s["id"])
            doc["analysis"]["key"] = None             # the duplicate re-checks its own sources
        campaigns._write_json(dst / path.relative_to(src), doc)
    _summarise(target_id)


# ------------------------------------------------------------------- jobs

def job(campaign_id):
    with _lock:
        return copy.deepcopy(_jobs.get(campaign_id))


def start(campaign_id, replace_draft=False, force=False, generate=None):
    """Run ``analyze`` in the background (Studio polls ``job``)."""
    campaigns.load(campaign_id)
    with _lock:
        running = _jobs.get(campaign_id)
        if running and running["status"] == "running":
            raise RequirementsError("This campaign is already being analysed.")
        draft = _read(_dir(campaign_id) / "draft.json")
        if draft and draft.get("user_modified") and not replace_draft:
            raise NeedsConfirmation("The current draft has your changes. Analysing again "
                                    "replaces it (it is kept as a previous version).",
                                    "draft_modified")
        _jobs[campaign_id] = {"status": "running", "done": 0, "total": 0,
                              "message": "Starting", "started": time.time(), "error": None}

    def progress(done, total, message):
        with _lock:
            _jobs[campaign_id].update(done=done, total=total, message=message)

    def run():
        try:
            result = analyze(campaign_id, generate=generate, replace_draft=replace_draft,
                             force=force, progress=progress)
            with _lock:
                _jobs[campaign_id].update(
                    status="done", finished=time.time(),
                    message=("Nothing changed since the last analysis; the existing "
                             "requirements were kept." if result.get("unchanged") else
                             f"Analysis finished: {len(result['requirements'])} requirements "
                             f"({result['analysis']['calls']} AI requests, "
                             f"{result['analysis']['cached_parts']} reused)."))
        except Exception as exc:                        # noqa: BLE001 - reported to the user
            applog.warning("campaign.analysis", "Campaign analysis failed", exc=exc,
                           campaign=campaign_id)
            with _lock:
                _jobs[campaign_id].update(status="failed", error=str(exc),
                                          message=str(exc), finished=time.time())

    threading.Thread(target=run, daemon=True, name=f"campaign-analysis-{campaign_id}").start()
    return job(campaign_id)
