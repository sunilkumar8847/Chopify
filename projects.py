"""Shared, resumable local project pipeline for CLI and dashboard."""
import hashlib
import json
import subprocess
import math
import re
import threading
import time
import uuid
from pathlib import Path

import download_and_transcribe as dt
import boundaries
import framing
import applog
import highlights
import hinglish
import llm
import render_clips
import score_clips
import evidence
import visual
import ingest
import sections
import branding
import subtitles
import tighten
import transcription
from captions import update_transcript

DEFAULT_OPTIONS = {"aspect": "16:9", "style": "default", "tighten": False,
                   # Phase 4: -14 LUFS two-pass normalization for new projects
                   # (saved projects keep the value they were created with).
                   "loudnorm": True, "whisper_model": "medium", "device": "cpu",
                   "min_len": 15, "max_len": 300, "max_clips": None,
                   "min_score": 8.0, "preferred_len": None,
                   # Phase 2: AI highlight judging (falls back to rule scores
                   # when Ollama or the model is missing).
                   "highlights": True, "llm_provider": "ollama",
                   "llm": "qwen2.5:3b",
                   # Phase 3: keep each clip's setup and payoff (auto) or the
                   # discovered boundaries exactly (fixed).
                   "duration_mode": "auto",
                   # How clips are found: "auto" (scored windows, minimum score)
                   # or "story" (AI reads the whole transcript for complete
                   # stories; adaptive selection). New projects use "story".
                   "clip_mode": "auto",
                   "search": None, "semantic": None,
                   "embed_model": "nomic-embed-text", "brand": None,
                   "layout": "single", "centers": [0.25, 0.75], "caption": None,
                   # Layout "stream": streamer facecam on top (split_ratio of
                   # the height), gameplay below. facecam: manual region
                   # {x, y, w, h} (0-1 of the source) or None = detect.
                   # gameplay_framing: track (follow the subject), wide
                   # (whole frame) or manual (fixed crop at gameplay_x).
                   "split_ratio": 0.38, "facecam": None,
                   "gameplay_framing": "track", "gameplay_x": None,
                   # Phase 4: how vertical/square output is framed.
                   "framing": "auto",
                   # Output policy: generated text is Roman-script Hinglish.
                   # True also asks the LLM to polish transliterated spelling
                   # (validated word by word; rules alone are the default).
                   "hinglish_ai": False,
                   # Speed profile and subtitle-first transcripts. These
                   # defaults keep saved projects exactly as they were;
                   # new projects get NEW_PROJECT_DEFAULTS.
                   "profile": "accurate", "subtitles": "off",
                   # Phase 1: "local" (faster-whisper) or an AI Gateway route
                   # such as "groq:whisper-large-v3-turbo".
                   "transcriber": "local"}

# What a project created today starts with (unless the caller chose).
# whisper_model None means "the profile's model"; device auto picks the GPU
# when it works and warns visibly when it falls back to CPU.
NEW_PROJECT_DEFAULTS = {"profile": "balanced", "subtitles": "auto", "clip_mode": "story",
                        "device": "auto", "whisper_model": None,
                        # Gaming story clips: vertical 1080x1920, 75-120 s.
                        "aspect": "9:16", "min_len": 75, "max_len": 120}
# Options added with the stream layout; left out of render cache keys while a
# project does not use it, so earlier renders stay valid.
STREAM_KEYS = ("split_ratio", "facecam", "gameplay_framing", "gameplay_x")
# Hard limit for vertical Shorts (YouTube allows 180 s; Chopify keeps 120).
SHORTS_MAX_SECONDS = 120


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _retry_sharing(action, attempts=20, delay=0.05):
    """Retry briefly when Windows reports the file is open in another thread.

    Replacing or reading project.json while Studio polls it can raise
    PermissionError for a few milliseconds on Windows.
    """
    for attempt in range(attempts):
        try:
            return action()
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay)


def atomic_json(path, data):
    path = Path(path)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    _retry_sharing(lambda: temp.replace(path))


def read_json(path):
    return json.loads(_retry_sharing(
        lambda: Path(path).read_text(encoding="utf-8-sig")))


def file_identity(path):
    path = Path(path).resolve()
    stat = path.stat()
    return [str(path), stat.st_size, stat.st_mtime_ns]


def validate_options(options):
    unknown = set(options) - set(DEFAULT_OPTIONS)
    if unknown:
        raise ValueError(f"Unknown settings: {', '.join(sorted(unknown))}")
    result = {**DEFAULT_OPTIONS, **options}
    if result["aspect"] not in render_clips.ASPECTS or result["style"] not in render_clips.CAPTION_STYLES:
        raise ValueError("Unknown aspect ratio or caption style.")
    if result["layout"] not in {"single", "split", "stream"}:
        raise ValueError("Layout must be single, split or stream.")
    if result["layout"] == "split" and result["aspect"] != "9:16":
        raise ValueError("Podcast split-screen requires aspect 9:16.")
    if result["layout"] == "stream" and result["aspect"] != "9:16":
        raise ValueError("The streamer/gameplay layout requires aspect 9:16.")
    ratio = result["split_ratio"]
    if ratio is None:
        ratio = result["split_ratio"] = DEFAULT_OPTIONS["split_ratio"]
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or \
            not math.isfinite(ratio) or not 0.25 <= ratio <= 0.5:
        raise ValueError("split_ratio (facecam share of the height) must be 0.25-0.5.")
    cam = result["facecam"]
    if cam is not None:
        if isinstance(cam, (list, tuple)) and len(cam) == 4:
            cam = dict(zip("xywh", cam))
        if not isinstance(cam, dict) or set(cam) != set("xywh") or any(
                isinstance(cam[k], bool) or not isinstance(cam[k], (int, float))
                or not math.isfinite(cam[k]) for k in "xywh"):
            raise ValueError("facecam must be {x, y, w, h} between 0 and 1, or null.")
        if not (0 <= cam["x"] < 1 and 0 <= cam["y"] < 1 and 0.02 <= cam["w"] <= 1
                and 0.02 <= cam["h"] <= 1 and cam["x"] + cam["w"] <= 1.001
                and cam["y"] + cam["h"] <= 1.001):
            raise ValueError("facecam must be {x, y, w, h} between 0 and 1, or null.")
        result["facecam"] = {k: round(float(cam[k]), 4) for k in "xywh"}
    if result["gameplay_framing"] is None:
        result["gameplay_framing"] = DEFAULT_OPTIONS["gameplay_framing"]
    if result["gameplay_framing"] not in ("track", "wide", "manual"):
        raise ValueError("gameplay_framing must be track, wide or manual.")
    gx = result["gameplay_x"]
    if gx is not None and (isinstance(gx, bool) or not isinstance(gx, (int, float))
                           or not math.isfinite(gx) or not 0 <= gx <= 1):
        raise ValueError("gameplay_x must be between 0 and 1, or null.")
    for key in ("min_len", "max_len"):
        if isinstance(result[key], bool) or not isinstance(result[key], int) or not 1 <= result[key] <= 3600:
            raise ValueError(f"{key} must be an integer from 1 to 3600.")
    if result["aspect"] == "9:16" and result["max_len"] > SHORTS_MAX_SECONDS:
        # Hard limit, not a suggestion: Shorts never exceed 120 s.
        result["max_len"] = SHORTS_MAX_SECONDS
    if result["min_len"] > result["max_len"]:
        raise ValueError("Minimum clip length cannot exceed maximum clip length.")
    if result["max_clips"] is not None and (
            isinstance(result["max_clips"], bool) or not isinstance(result["max_clips"], int)
            or not 1 <= result["max_clips"] <= 3600):
        raise ValueError("max_clips must be an integer from 1 to 3600 or null.")
    if result["min_score"] is not None and (not isinstance(result["min_score"], (int, float))
            or not math.isfinite(result["min_score"]) or not 0 <= result["min_score"] <= 10):
        raise ValueError("Minimum score must be between 0 and 10.")
    if result["preferred_len"] is not None:
        try:
            preferred = score_clips.parse_duration(result["preferred_len"])
        except ValueError as exc:
            raise ValueError(f"preferred_len is invalid. {exc}") from exc
        preferred = float(max(result["min_len"], min(result["max_len"], preferred)))
        result["preferred_len"] = int(preferred) if preferred.is_integer() else preferred
    if result["device"] not in {"cpu", "cuda", "auto"}:
        raise ValueError("Device must be cpu, cuda or auto.")
    if result["profile"] is None:
        result["profile"] = DEFAULT_OPTIONS["profile"]
    if result["profile"] not in transcription.PROFILES:
        raise ValueError("profile must be accurate, balanced or fast.")
    if result["subtitles"] is None:
        result["subtitles"] = DEFAULT_OPTIONS["subtitles"]
    if result["subtitles"] not in transcription.SUBTITLE_MODES:
        raise ValueError("subtitles must be auto or off.")
    if result["whisper_model"] == "":
        result["whisper_model"] = None
    if result["transcriber"] is None:
        result["transcriber"] = "local"
    if result["transcriber"] != "local":
        from ai import registry
        from ai.compat import is_cloud_route
        provider, _, model = str(result["transcriber"]).partition(":")
        if (not is_cloud_route(result["transcriber"]) or provider not in registry.REGISTRY
                or not registry.REGISTRY[provider].catalogue_supports("transcribe", model)):
            raise ValueError("transcriber must be local or a provider:model that can transcribe.")
    if result["search"] and result["semantic"]:
        raise ValueError("Choose keyword search or semantic search, not both.")
    centers = result["centers"]
    if not isinstance(centers, (list, tuple)) or len(centers) != 2 or any(
            not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 1 for v in centers):
        raise ValueError("Provide two speaker centers between 0 and 1.")
    for key in ("whisper_model", "embed_model", "llm", "search", "semantic", "brand"):
        if result[key] is not None and (not isinstance(result[key], str) or len(result[key]) > 2000):
            raise ValueError(f"{key} must be text.")
    for key in ("tighten", "loudnorm"):
        if not isinstance(result[key], bool):
            raise ValueError(f"{key} must be true or false.")
    if result["highlights"] is None:
        result["highlights"] = DEFAULT_OPTIONS["highlights"]
    if not isinstance(result["highlights"], bool):
        raise ValueError("highlights must be true or false.")
    if result["llm_provider"] is None:
        result["llm_provider"] = DEFAULT_OPTIONS["llm_provider"]
    if result["llm_provider"] not in llm.PROVIDERS:
        raise ValueError(f"Unknown LLM provider: {result['llm_provider']}")
    if result["framing"] is None:
        result["framing"] = DEFAULT_OPTIONS["framing"]
    if result["framing"] not in framing.MODES:
        raise ValueError("framing must be auto, track, center or fit.")
    if result["hinglish_ai"] is None:
        result["hinglish_ai"] = False
    if not isinstance(result["hinglish_ai"], bool):
        raise ValueError("hinglish_ai must be true or false.")
    if result.get("clip_mode") is None:
        result["clip_mode"] = DEFAULT_OPTIONS["clip_mode"]
    if result["clip_mode"] not in ("auto", "story"):
        raise ValueError("clip_mode must be auto or story.")
    if result["duration_mode"] is None:
        result["duration_mode"] = DEFAULT_OPTIONS["duration_mode"]
    if result["duration_mode"] not in boundaries.MODES:
        raise ValueError("duration_mode must be auto or fixed.")
    if result["caption"] is not None:
        result["caption"] = branding.validate_caption(result["caption"])
    return result


def score_options(options):
    keys = ("llm", "search", "semantic", "embed_model", "min_score",
            "max_clips", "min_len", "max_len", "preferred_len")
    return {key: options[key] for key in keys}


STAGE_OPERATIONS = {"source": "source.download", "transcribe": "transcribe",
                    "discover": "discover", "select": "select", "render": "render",
                    "preview": "render"}


def text_converter(path, options, log=None):
    """The project's Hinglish converter (rules; plus AI spelling if enabled)."""
    provider = None
    if options.get("hinglish_ai") and options.get("llm"):
        try:
            provider = llm.get_provider(options.get("llm_provider") or "ollama",
                                            options["llm"])
        except ValueError:
            provider = None
    return hinglish.Converter(path, provider, log or (lambda m: print(m, flush=True)))


def apply_text_policy(path, options=None, converter=None):
    """Rewrite generated text in segments.json as Roman Hinglish.

    Hooks (clip titles and file names) and AI judge text are converted; the
    original hook is kept in ``hook_original``. Idempotent and cheap, so it
    also upgrades projects selected before the policy existed, without
    re-running discovery or judging. Returns the number of changed fields.
    """
    path = Path(path)
    segments_path = path / "segments.json"
    if not segments_path.is_file():
        return 0
    segments = read_json(segments_path)
    converter = converter or text_converter(path, options or {})
    changed = 0
    for segment in segments:
        if hinglish.has_devanagari(segment.get("hook")):
            segment.setdefault("hook_original", segment["hook"])
            segment["hook"] = converter.text(segment["hook"])
            changed += 1
        judge = segment.get("judge")
        if isinstance(judge, dict):
            for field in ("summary", "reason"):
                if hinglish.has_devanagari(judge.get(field)):
                    judge[field] = converter.text(judge[field])
                    changed += 1
        if hinglish.has_devanagari(segment.get("reason")):
            segment["reason"] = converter.text(segment["reason"])
            changed += 1
    if changed:
        atomic_json(segments_path, segments)
    # Exported clips' metadata files (titles, descriptions, hashtags) are
    # text only, so they are upgraded in place. Burned-in captions and SRT
    # are not: they must match the video, so "Export again" redoes both.
    for meta_path in sorted((path / "clips").glob("*.meta.json")):
        try:
            meta = read_json(meta_path)
        except (OSError, ValueError):
            continue
        fields = [k for k in ("title", "description") if hinglish.has_devanagari(meta.get(k))]
        tags = meta.get("hashtags") or []
        if fields or any(hinglish.has_devanagari(t) for t in tags):
            for key in fields:
                meta.setdefault(f"{key}_original", meta[key])
                meta[key] = converter.text(meta[key])
            meta["hashtags"] = [t for t in (hinglish.romanize(t) for t in tags) if t.strip("#")]
            atomic_json(meta_path, meta)
            changed += 1
    return changed


def legacy_caption_clips(path):
    """Exported clips whose captions predate the Roman Hinglish policy."""
    clips = []
    for srt in sorted((Path(path) / "clips").glob("*.srt")):
        try:
            if hinglish.has_devanagari(srt.read_text(encoding="utf-8")):
                clips.append(srt.with_suffix(".mp4").name)
        except OSError:
            continue
    return clips


def score_keys(transcript_key, data, options):
    """Return (discovery_key, selection_key) for split stage caching."""
    discovery_options = {key: options[key] for key in (
        "search", "semantic", "embed_model", "min_len", "max_len",
        "preferred_len")}
    if transcription.needs_refine(data):
        # Caption transcripts change where clips are refined with Whisper;
        # that must not re-run discovery. Their content is the caption
        # track (digest) plus any manual edits.
        data = {**{k: v for k, v in data.items()
                   if k not in ("words", "segments", "refined")},
                "edits": [r for r in data.get("refined") or [] if r.get("by") == "edit"]}
    discovery_key = digest([transcript_key, data, discovery_options,
                            evidence.EVIDENCE_VERSION,
                            visual.FEATURE_VERSION])
    selection_options = {key: options[key] for key in (
        "min_score", "max_clips", "llm")}
    selection_options["hooks"] = score_clips.HOOK_VERSION
    if options.get("clip_mode") == "story":
        import story
        selection_options.update(clip_mode=["story", story.VERSION, story.PROMPT_VERSION],
                                 llm_provider=options.get("llm_provider"),
                                 min_len=options.get("min_len"), max_len=options.get("max_len"))
    if options.get("highlights"):
        # Judge results are cached separately, so re-selecting is cheap.
        selection_options.update(
            highlights=[highlights.VERSION, highlights.PROMPT_VERSION],
            llm_provider=options.get("llm_provider"),
            embed_model=options.get("embed_model"))
    if options.get("duration_mode", "auto") == "auto":
        selection_options.update(
            duration_mode=["auto", boundaries.VERSION],
            aspect=options.get("aspect"), min_len=options.get("min_len"),
            max_len=options.get("max_len"),
            preferred_len=options.get("preferred_len"))
    selection_key = digest([discovery_key, selection_options])
    return discovery_key, selection_key


def project_path(root, project_id):
    if not re.fullmatch(r"[a-f0-9]{12}", project_id):
        raise ValueError("Invalid project ID.")
    return Path(root) / project_id


def ai_defaults(options):
    """New projects follow the AI settings' routes (recorded per project, so a
    later change of settings never re-transcribes or re-judges old projects)."""
    options = options or {}
    try:
        from ai import policy
        routes = policy.load().get("routes") or {}
    except Exception:                       # noqa: BLE001 - settings unreadable: local
        return {}
    out = {}
    talk = routes.get("transcribe") or {}
    if "transcriber" not in options and talk.get("provider") not in (None, "local"):
        out["transcriber"] = f"{talk['provider']}:{talk['model']}"
    text = routes.get("generate") or {}
    if ("llm_provider" not in options and "llm" not in options
            and text.get("provider") not in (None, "local")):
        out.update(llm_provider="gateway", llm=f"{text['provider']}:{text['model']}")
    return out


def campaign_lengths(options, limits, chosen=()):
    """Fit a new campaign project's default clip lengths to the campaign.

    ``limits`` is (min s or None, max s or None) from the campaign's duration
    requirements. The 75-120 s story defaults cannot satisfy, say, a 10-45 s
    campaign, so lengths the caller did not choose (``chosen``) are moved
    inside the campaign's range. Chosen lengths are never changed: a real
    conflict is still reported at discovery."""
    low, high = limits
    result = dict(options)
    if "max_len" not in chosen and high:
        result["max_len"] = max(1, min(result["max_len"], int(math.floor(high))))
    if "min_len" not in chosen:
        if low:
            result["min_len"] = max(result["min_len"], int(math.ceil(low)))
        if result["min_len"] > result["max_len"]:
            floor = int(math.ceil(low)) if low else 1
            result["min_len"] = max(floor, min(DEFAULT_OPTIONS["min_len"], result["max_len"]))
    return result


def create_project(root, source, options):
    project_id = uuid.uuid4().hex[:12]
    return init_project(project_path(root, project_id), source, options, project_id)


def init_project(path, source, options, project_id=None):
    if not isinstance(source, str) or not source.strip() or len(source) > 8000:
        raise ValueError("Provide a video path or URL.")
    options = validate_options({**NEW_PROJECT_DEFAULTS, **ai_defaults(options), **{
        k: v for k, v in (options or {}).items()
        if not (k in NEW_PROJECT_DEFAULTS and v is None)}})
    source = source.strip()
    if Path(source).expanduser().is_file():
        source = str(Path(source).expanduser().resolve())
    project_id = project_id or uuid.uuid4().hex[:12]
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    state = {"id": project_id, "source": source.strip(), "options": options,
             "status": "new", "stage": "waiting", "created": time.time(),
             "updated": time.time(), "cache": {}, "renders": {}, "error": None,
             # New projects clean up supporting files once every final clip
             # is uploaded and verified on YouTube (final clips are kept).
             "storage": {"auto_cleanup": True}}
    save_project(path, state)
    return state


def set_campaign(path, campaign_id):
    """Link a project to a campaign (Phase 12) or unlink it (None).

    Stored outside ``options`` so render cache keys of projects without a
    campaign never change."""
    if campaign_id is not None:
        import campaigns
        campaigns.load(campaign_id)                 # exists and is readable
    def change(state):
        if campaign_id is None:
            state.pop("campaign", None)
        else:
            old = state.get("campaign") or {}
            state["campaign"] = {"id": campaign_id,
                                 "associated_at": old.get("associated_at") if
                                 old.get("id") == campaign_id else time.time()}
    return update_project(path, change)


def campaign_for(state):
    """The linked campaign's context, or None (errors are reported, not raised)."""
    link = state.get("campaign") or {}
    if not link.get("id"):
        return None
    import campaign_context
    try:
        return campaign_context.load(link["id"])
    except ValueError as exc:
        print(f"Campaign {link['id']} could not be loaded ({exc}); clips are found "
              "without it.", flush=True)
        return None


def campaign_render_args(plan, campaign, segment):
    """render() arguments for a campaign clip (logo, text, size, metadata)."""
    fit = segment.get("campaign") or {}
    return {"logo": plan["logo"], "overlays": plan["overlays"], "size": plan["size"],
            "extra_meta": {"campaign": {
                "campaign_id": campaign["id"], "campaign_name": campaign["name"],
                "requirements_source": campaign["source"],
                "requirements_version": campaign["version"],
                "requirements_digest": campaign["digest"],
                "settings_digest": plan["digest"], "settings": plan["settings"],
                "rendered_at": time.time(),
                "candidate": {"start": segment.get("start"), "end": segment.get("end"),
                              "title": segment.get("hook"), "score": segment.get("overall"),
                              "relevance": fit.get("relevance"),
                              "matched": fit.get("matched") or [],
                              "unmet": fit.get("unmet") or [],
                              "evidence": fit.get("evidence") or [],
                              "explanation": fit.get("explanation")}}}}


def read_project(path):
    return read_json(Path(path) / "project.json")


def save_project(path, state):
    state["updated"] = time.time()
    atomic_json(Path(path) / "project.json", state)


_STATE_LOCK = threading.RLock()


def update_project(path, mutate):
    """Read the latest project.json, apply ``mutate(state)``, save, return it.

    Background threads (the live recorder) use this so they only change the
    fields they own instead of overwriting a stale copy of the whole state.
    """
    with _STATE_LOCK:
        state = read_project(path)
        mutate(state)
        save_project(path, state)
        return state


def edit_transcript(path, words):
    path = Path(path)
    old = read_json(path / "transcript.json")
    data = transcription.lock_edits(old, update_transcript(old, words))
    atomic_json(path / "transcript.json", data)
    state = read_project(path)
    # Preserve candidate time ranges for manual editing; changed words invalidate renders.
    state["status"] = "review"
    save_project(path, state)
    return data


def length_problem(segment, options):
    """Why a clip may not be rendered for these options, or None.

    Story projects also enforce their minimum: a story clip shorter than the
    project's minimum (75 s for gaming story projects) is never exported.
    Story limits are exact (no tolerance); other projects keep 0.05 s over
    the hard limit for rounding."""
    hard = boundaries.ceiling(options.get("max_len"), options.get("aspect"))
    length = float(segment["end"]) - float(segment["start"])
    story = options.get("clip_mode") == "story"
    if length > hard + (1e-6 if story else 0.05):
        shown = f"{length:.1f}" if story else f"{length:.0f}"
        return (f"Clip is {shown}s; the limit for {options.get('aspect')} is "
                f"{hard:.0f}s. Shorten it in the clip editor.")
    minimum = options.get("min_len")
    if story and minimum and length < float(minimum) - 1e-6:
        return (f"Clip is {length:.1f}s; this story project's minimum is {minimum}s. "
                "Lengthen it in the clip editor or lower the minimum.")
    return None


SENTENCE_GAP = 0.6       # a pause this long (s) ends a sentence without punctuation
END_PAD, START_PAD = 0.2, 0.1
# Encoding can shorten or lengthen a clip by a frame or two; when the length
# is chosen freely (silence after the last sentence), aim this far inside it.
RENDER_MARGIN = 0.15


def snap_to_words(segment, words, max_len, min_len=None, duration=None):
    """Story-clip boundaries on whole words and whole sentences of the exact
    transcript timing, with the clip between ``min_len`` and ``max_len``.

    - The start moves back to the beginning of the sentence it cuts into.
    - An end that cuts a word or an unfinished sentence moves forward to where
      that sentence ends (however far, as long as the clip stays within
      ``max_len``); if that is too long, back to the end of the previous
      sentence, if the clip then still reaches ``min_len``.
    - A clip shorter than ``min_len`` is extended into the silence after its
      last sentence, then by whole following sentences, up to ``max_len``.

    When no complete-sentence boundary fits both limits the clip is returned
    with ``boundary_problem`` (the reason) and ``needs_review`` set; it is
    never cut mid-word or mid-sentence to fit."""
    start, end = float(segment["start"]), float(segment["end"])
    ordered = sorted((w for w in words if w.get("start") is not None
                      and w.get("end") is not None), key=lambda w: float(w["start"]))
    overlapping = [i for i, w in enumerate(ordered)
                   if float(w["start"]) < end and float(w["end"]) > start]
    if not overlapping:
        return segment
    lo = float(min_len) if min_len else 0.0
    hi = float(max_len)
    total = float(duration) if duration else None

    def w_start(j):
        return float(ordered[j]["start"])

    def w_end(j):
        return float(ordered[j]["end"])

    def ends_sentence(j):
        word = str(ordered[j].get("word", "")).strip()
        return (word.endswith((".", "!", "?")) or j + 1 >= len(ordered)
                or w_start(j + 1) - w_end(j) > SENTENCE_GAP)

    def sentence_end(j, merge=True):
        """Last word of the sentence containing word ``j``; with ``merge`` a
        sentence that starts inside the end padding is finished too, so the
        clip does not end on its first word."""
        while not ends_sentence(j):
            j += 1
        while merge and j + 1 < len(ordered) and w_start(j + 1) < w_end(j) + END_PAD:
            j += 1
            while not ends_sentence(j):
                j += 1
        return j

    def finish(j):
        """End time finishing word ``j``'s sentence within ``max_len``, or the
        shortest such end when none fits (the caller reports it)."""
        merged = end_after(sentence_end(j))
        if merged - new_start <= hi:
            return merged
        return end_after(sentence_end(j, merge=False))

    def sentence_start(j):
        while j > 0 and not ends_sentence(j - 1):
            j -= 1
        return j

    def end_after(j):
        """Clip end after word ``j``: padded, never into the next word."""
        t = w_end(j) + END_PAD
        if j + 1 < len(ordered):
            t = min(t, max(w_end(j), w_start(j + 1)))
        return min(t, total) if total else t

    def start_before(j):
        t = w_start(j) - START_PAD
        if j > 0:
            t = max(t, min(w_start(j), w_end(j - 1)))
        return max(0.0, t)

    def review(reason):
        return {**segment, "boundary_problem": reason, "needs_review": True}

    first, last = overlapping[0], overlapping[-1]
    notes = []
    # -- start: never inside a word, never inside a sentence
    s0 = sentence_start(first)
    new_start = start
    if w_start(first) < start or s0 != first:
        new_start = start_before(s0)
        notes.append("start moved to the beginning of its sentence")
    # -- end: never inside a word, never inside a sentence
    new_end = end
    if w_end(last) > end or not ends_sentence(last):
        forward = finish(last)
        prev = sentence_start(last) - 1          # last word of the previous sentence
        back = end_after(prev) if prev >= s0 else None
        if forward - new_start <= hi:
            new_end = forward
            notes.append("end moved forward to where the sentence finishes")
        elif back is not None and back - new_start >= lo:
            new_end = back
            notes.append("end moved back to the previous complete sentence")
        else:
            options_text = (f"finishing the last sentence makes it {forward - new_start:.1f} s"
                            + (f" and ending on the previous sentence makes it "
                               f"{back - new_start:.1f} s" if back is not None else ""))
            return review(f"No complete-sentence ending fits {lo:g}-{hi:g} s: "
                          f"{options_text}.")
    # -- minimum: silence after the last sentence first, then whole sentences
    if lo and new_end - new_start < lo:
        j = max(i for i, w in enumerate(ordered) if w_start(i) < new_end)
        while True:
            room = (w_start(j + 1) - 0.05 if j + 1 < len(ordered)
                    else (total if total else float("inf")))
            wanted = new_start + min(lo + RENDER_MARGIN, hi)
            if room >= wanted:
                new_end = max(new_end, wanted)
                notes.append("end extended into the pause after the last sentence "
                             "to reach the minimum")
                break
            if j + 1 >= len(ordered):
                return review(f"Too short: {new_end - new_start:.1f} s of complete "
                              f"sentences and the video ends there (minimum {lo:g} s).")
            added = finish(j + 1)
            if added - new_start > hi:
                return review(f"Too short: {new_end - new_start:.1f} s of complete "
                              f"sentences; adding the next sentence makes it "
                              f"{added - new_start:.1f} s (limit {hi:g} s).")
            new_end = added
            j = max(i for i, w in enumerate(ordered) if w_start(i) < new_end)
            notes.append("next sentence added to reach the minimum")
            if new_end - new_start >= lo:
                break
    if lo and new_end - new_start < lo + RENDER_MARGIN:
        # a frame of encoding loss must not take it under the minimum: use the
        # pause after the last word when there is one
        j = max(i for i, w in enumerate(ordered) if w_start(i) < new_end)
        room = (w_start(j + 1) - 0.05 if j + 1 < len(ordered)
                else (total if total else float("inf")))
        new_end = max(new_end, min(new_start + lo + RENDER_MARGIN, room, new_start + hi))
    if new_end - new_start > hi:
        return review(f"{new_end - new_start:.1f} s with whole sentences is over the "
                      f"{hi:g} s limit.")
    # round outward (never into a shorter clip), but not past the limit
    out_start = max(0.0, math.floor(new_start * 100 + 1e-6) / 100)
    out_end = math.ceil(new_end * 100 - 1e-6) / 100
    if any(w_end(i) > out_start and w_end(i) <= new_start for i in range(len(ordered))):
        out_start = math.ceil(new_start * 100 - 1e-6) / 100      # not into the word before
    if (out_end - out_start > hi or (total and out_end > total)
            or any(new_end <= w_start(i) < out_end for i in range(len(ordered)))):
        out_end = math.floor(new_end * 100 + 1e-6) / 100
    if (out_start, out_end) == (round(start, 2), round(end, 2)):
        return segment
    notes = list((segment.get("boundaries") or {}).get("notes") or []) + [
        "snapped to whole words/sentences in the exact transcript timing"] + notes
    return {**segment, "start": out_start, "end": out_end,
            "duration": round(out_end - out_start, 2),
            "boundaries": {**(segment.get("boundaries") or {}), "notes": notes}}


def check_lengths(segments, options):
    """Raise when any edited clip is longer than the project's hard limit."""
    for index, segment in enumerate(segments, 1):
        problem = length_problem(segment, options)
        if problem:
            raise ValueError(f"Clip {index}: {problem}")


def validate_segments(segments, duration):
    if not isinstance(segments, list):
        raise ValueError("Candidates must be a list.")
    if not segments:
        return []
    result = []
    for item in segments:
        if not isinstance(item, dict):
            raise ValueError("Each clip must be an object.")
        start, end = float(item["start"]), float(item["end"])
        score = float(item.get("overall", 0))
        if not math.isfinite(start) or not math.isfinite(end) or not 0 <= start < end <= duration:
            raise ValueError("Clip times must be inside the source video.")
        if not math.isfinite(score) or not 0 <= score <= 10:
            raise ValueError("Clip score must be between 0 and 10.")
        record = dict(item)
        record.update(start=start, end=end,
                      hook=str(item.get("hook", "clip"))[:200], overall=score)
        result.append(record)
    return result


def observe_scenes(path, state, stage=None):
    """Phase 4 (observation only): label gameplay / breaks in the source video.

    Writes scenes.json and a summary in project.json; nothing is cut. A
    failure never stops the project.
    """
    import features
    if not features.enabled("scene_detection"):
        return None
    try:
        data = read_json(path / "transcript.json")
        video = Path(data.get("video") or "")
        if not video.is_file() or video.suffix.lower() not in ingest.VIDEO_EXTS:
            return None
        import scenes
        key = f"{scenes.VERSION}:{file_identity(video)}"
        if (state.get("cache") or {}).get("scenes") == key and (path / "scenes.json").exists():
            return state.get("scenes")
        if stage:
            stage("scenes")
        result = scenes.analyze(video, out=path / "scenes.json")
        state["scenes"] = {**result["summary"], "mode": result["mode"],
                           "count": len(result["scenes"])}
        state.setdefault("cache", {})["scenes"] = key
        save_project(path, state)
        applog.info("scenes.done", "Scenes classified (observation only)",
                    gameplay_share=result["summary"]["gameplay_share"],
                    scenes=len(result["scenes"]))
        return state["scenes"]
    except Exception as exc:              # noqa: BLE001 - observation must not break a run
        applog.warning("scenes.failed", f"Scene classification skipped: {exc}")
        return None


def run_project(path, action="all", preview=False, pick=None, resume=True, progress=None):
    """Prepare candidates or render saved candidates; checkpoint every successful clip."""
    # Log lines written during this run carry the project id (only this run:
    # a CLI batch runs several projects in one process).
    with applog.bound(project_id=Path(path).resolve().name):
        return _run_project(path, action, preview, pick, resume, progress)


def _run_project(path, action, preview, pick, resume, progress):
    path = Path(path).resolve()
    state = read_project(path)
    options = validate_options(state["options"])
    if action not in {"all", "prepare", "render"}:
        raise ValueError("Unknown project action.")
    current = {"name": None, "started": time.time()}
    applog.info("job.run", f"{action}{' preview' if preview else ''} started in worker",
                action=action)

    def stage(name):
        finish_stage()
        current["name"], current["started"] = name, time.time()
        applog.info(STAGE_OPERATIONS.get(name.split()[0], "stage"),
                    f"{name} started", stage=name, event="started")
        state.update(status="running", stage=name, error=None,
                     progress={"stage": name, "done": 0, "total": 0,
                               "detail": ""})
        save_project(path, state)
        print(f"[{state['id']}] {name}", flush=True)
        if progress:
            progress(name)

    def finish_stage():
        if current["name"]:
            applog.info(STAGE_OPERATIONS.get(current["name"].split()[0], "stage"),
                        f"{current['name']} completed", stage=current["name"],
                        event="completed",
                        seconds=round(time.time() - current["started"], 2))
        current["name"] = None

    def transcribe_progress(done, total):
        state["progress"] = {"stage": "transcribe", "done": int(done),
                             "total": int(total),
                             "detail": f"chunk {done}/{total}"}
        save_project(path, state)

    last_report = {"at": 0.0}

    def audio_progress(done, total):
        # Seconds of audio transcribed; saved at most every 5 seconds.
        now = time.time()
        if now - last_report["at"] < 5 and done < total:
            return
        last_report["at"] = now
        started = (state.get("transcription") or {}).get("started") or now
        detail = f"{_clock(done)} of {_clock(total)} transcribed"
        if done > 0 and now - started > 20:
            left = (now - started) / done * (total - done)
            detail += f" · about {max(1, round(left / 60))} min left"
        state["progress"] = {"stage": "transcribe", "done": int(done),
                             "total": int(total), "detail": detail}
        save_project(path, state)

    try:
        if action in {"all", "prepare"}:
            stage("source")
            source_input = state["source"]
            local = Path(source_input).expanduser()
            is_url = ingest.is_url(source_input)
            if not is_url and not local.is_file():
                raise ValueError(
                    f"Video file does not exist or URL is invalid: {source_input}")
            if not is_url and local.suffix.lower() not in ingest.VIDEO_EXTS:
                raise ValueError(
                    "Use a video file: MP4, MKV, WebM, MOV, M4V or AVI.")
            identity = file_identity(local) if local.is_file() else source_input
            source_key = digest(identity)
            cached_meta = (resume
                           and state["cache"].get("source_meta") == source_key
                           and isinstance(state.get("source_meta"), dict)
                           # live/upcoming status changes; always re-check it
                           and state["source_meta"].get("live_status")
                           not in ingest.TRANSIENT_LIVE)
            if cached_meta:
                meta = state["source_meta"]
            else:
                meta = ingest.probe_source(source_input)
                meta.pop("formats", None)
                meta = {**meta, "long": ingest.is_long_source(meta)}
                state["source_meta"] = meta
                state["cache"]["source_meta"] = source_key
                save_project(path, state)
            if is_url and meta.get("live_status") in ingest.BLOCKED_LIVE:
                # Downloading a live URL would record until the stream ends,
                # silently and with no way to stop it. Recording is separate.
                raise ValueError(ingest.live_block_message(meta))
            long = bool(meta.get("long", ingest.is_long_source(meta)))

            source = Path(state.get("video", "__missing__"))
            media_kind = str(meta.get("media_kind") or "")
            render_from_sections = bool(meta.get("render_from_sections", False))
            if (not resume or state["cache"].get("source") != source_key
                    or not source.is_file()):
                if is_url and long:
                    ingest.check_disk(path, None)
                    source, media_kind = ingest.download_discovery(
                        source_input, path, meta)
                    render_from_sections = True
                elif is_url:
                    ingest.check_disk(path, meta.get("estimated_size"))
                    source = dt.resolve_source(source_input, path)
                    media_kind = "video"
                    render_from_sections = False
                else:
                    source = dt.resolve_source(source_input, path)
                    media_kind = "video"
                    render_from_sections = False
                if not media_kind:
                    media_kind = ("audio"
                                  if source.suffix.lower() in ingest.AUDIO_EXTS
                                  else "video")
                state["video"] = str(source)
                state["cache"]["source"] = source_key
                state["cache"]["source_media"] = digest(file_identity(source))
                meta = {**meta, "long": long, "media_kind": media_kind,
                        "render_from_sections": render_from_sections}
                if is_url:
                    meta["discovery"] = str(source)
                state["source_meta"] = meta
                save_project(path, state)
            else:
                if not media_kind:
                    media_kind = ("audio"
                                  if source.suffix.lower() in ingest.AUDIO_EXTS
                                  else "video")
                render_from_sections = bool(
                    render_from_sections and is_url and long)
                meta = {**meta, "long": long, "media_kind": media_kind,
                        "render_from_sections": render_from_sections}
                if is_url:
                    meta["discovery"] = str(source)
                state["source_meta"] = meta

            stage("transcribe")
            settings = transcription.plan(options)
            transcript_key = digest([
                dt.TRANSCRIPT_VERSION, file_identity(source),
                settings["model"], options["device"], bool(long),
                media_kind, bool(render_from_sections), source_input,
                *transcription.cache_key_parts(settings)])
            transcript_path = path / "transcript.json"
            if (not resume or state["cache"].get("transcript") != transcript_key
                    or not transcript_path.exists()):
                duration = meta.get("duration")
                if duration is None:
                    try:
                        duration = ingest.probe_source(
                            str(source)).get("duration")
                    except (OSError, ValueError):
                        duration = None
                media_only = (is_url and long and media_kind == "video"
                              and meta.get("has_audio") is False)
                if media_only and not duration:
                    raise ValueError(
                        "Cannot determine the duration of the silent source.")
                source_identity = file_identity(source)
                if media_only:
                    dt.write_media_transcript(
                        source, path, duration, source=source_input,
                        media_kind=media_kind,
                        render_from_sections=render_from_sections,
                        identity=source_identity)
                else:
                    runtime = transcription.Runtime(settings)
                    state["transcription"] = {
                        **runtime.info(), "source": "whisper", "started": time.time(),
                        "estimate": transcription.estimate(
                            settings, duration, runtime.device == "cuda", is_url)}
                    save_project(path, state)
                    captions, refused = None, None
                    if is_url and settings["captions"] != "off":
                        stage("transcribe captions")
                        captions, refused = caption_transcript(
                            path, state, source, source_input, meta, duration,
                            runtime)
                        stage("transcribe")
                    if captions is not None:
                        captions.update({
                            "video": str(source), "transcript_version": dt.TRANSCRIPT_VERSION,
                            "chunked": False, "chunks": 0, "media_kind": media_kind,
                            "render_from_sections": bool(render_from_sections),
                            "source": str(source_input), "source_duration": captions["duration"],
                            "source_identity": source_identity})
                        atomic_json(transcript_path, captions)
                        state["transcription"].update(
                            source=captions["transcript_source"],
                            track=captions["captions"]["track"],
                            agreement=captions["captions"]["verification"]["similarity"])
                    else:
                        if refused:
                            print(f"Captions not used: {refused}. Transcribing with "
                                  "Whisper instead.", flush=True)
                            applog.warning("captions.refused", refused)
                            state["transcription"]["captions_refused"] = refused
                        runtime.release()          # dt.transcribe loads its own
                        dt.transcribe(
                            source, path, settings["model"], runtime.device,
                            runtime.compute,
                            duration=duration if long else None,
                            chunked=bool(long), source=source_input,
                            media_kind=media_kind,
                            render_from_sections=render_from_sections,
                            identity=source_identity,
                            progress=transcribe_progress,
                            decode=settings["decode"],
                            audio_progress=audio_progress)
                    runtime.release()
                    elapsed = time.time() - state["transcription"]["started"]
                    state["transcription"]["seconds"] = round(elapsed, 1)
                    if duration:
                        state["transcription"]["realtime_factor"] = round(
                            elapsed / float(duration), 3)
                    if (is_url and long and media_kind == "audio"
                            and not read_json(transcript_path).get("words")):
                        visual = ingest.download_visual_discovery(
                            source_input, path)
                        data = read_json(transcript_path)
                        data.update(video=str(visual), media_kind="video")
                        atomic_json(transcript_path, data)
                        source = visual
                        media_kind = "video"
                        source_identity = file_identity(source)
                        state["video"] = str(source)
                        state["source_meta"] = {
                            **state.get("source_meta", {}),
                            "media_kind": "video",
                            "discovery": str(visual)}
                        state["cache"]["source_media"] = digest(source_identity)
                        transcript_key = digest([
                            dt.TRANSCRIPT_VERSION, source_identity,
                            settings["model"], options["device"],
                            bool(long), media_kind,
                            bool(render_from_sections), source_input,
                            *transcription.cache_key_parts(settings)])
                        print("No speech; switching discovery to the "
                              "low-resolution visual video.", flush=True)
                state["cache"]["transcript"] = transcript_key
                state["source_identity"] = source_identity
                state["progress"] = {"stage": "transcribe", "done": 1,
                                     "total": 1, "detail": "complete"}
                save_project(path, state)
            stage("discover")
            data = read_json(transcript_path)
            discovery_key, selection_key = score_keys(transcript_key, data, options)
            campaign = campaign_for(state)
            if campaign is not None:
                import story as story_mod
                selection_key = digest([selection_key, "campaign", campaign["digest"],
                                        story_mod.CAMPAIGN_PROMPT_VERSION,
                                        story_mod.VERSION, story_mod.PROMPT_VERSION])
            candidates_path = path / "candidates.json"
            selection_path = path / "selection.json"
            segments_path = path / "segments.json"
            # Story mode reads the topic as guidance for the judge (it never
            # removes other strong moments); strict keyword search is the
            # automatic mode's search, or the fallback without an AI judge.
            story_wanted = options.get("clip_mode") == "story" or campaign is not None
            topic_guides_story = bool(options["search"] and not options["semantic"]
                                      and story_wanted)
            if topic_guides_story:
                import story
                if story.available(options) is None:
                    topic_guides_story = False
            if options["semantic"] or (options["search"] and not topic_guides_story):
                combined_key = digest([discovery_key, selection_key])
                if (not resume or state["cache"].get("score") != combined_key
                        or not segments_path.exists()):
                    score_clips.run(path, **score_options(options))
                    state["cache"]["score"] = combined_key
                    save_project(path, state)
            else:
                if (not resume or state["cache"].get("discovery") != discovery_key
                        or not candidates_path.exists()):
                    score_clips.discover(
                        path, min_len=options["min_len"], max_len=options["max_len"],
                        preferred_len=options["preferred_len"])
                    state["cache"]["discovery"] = discovery_key
                    save_project(path, state)

                stage("select")
                story_provider = None
                if options.get("clip_mode") == "story" or campaign is not None:
                    import story
                    story_provider = story.available(options)
                    if story_provider is None:
                        print(("Campaign-aware discovery" if campaign is not None else
                               "Story mode") + " needs the AI judge; it is not available, so "
                              "clips are found with automatic scoring.", flush=True)
                if (story_provider is not None and (
                        not resume or state["cache"].get("selection") != selection_key
                        or not segments_path.exists() or not selection_path.exists())):
                    stage("stories")

                    def story_progress(done, total):
                        state["progress"] = {"stage": "stories", "done": done, "total": total,
                                             "detail": f"part {done}/{total} read"}
                        save_project(path, state)
                    min_len = options["min_len"]
                    max_len = min(options["max_len"], SHORTS_MAX_SECONDS)
                    if campaign is not None:
                        import campaign_context
                        low, high = campaign_context.duration_limits(campaign)
                        if low:
                            min_len = max(min_len, low)
                        if high:
                            max_len = min(max_len, high)
                        if min_len > max_len:
                            raise ValueError(
                                f"Clip length conflict: clips must last at least {min_len:g} s "
                                f"(project minimum {options['min_len']:g} s"
                                f"{f', campaign minimum {low:g} s' if low else ''}), but the "
                                f"campaign allows at most {max_len:g} s. No clip can satisfy "
                                "both: change the project minimum or check the campaign's "
                                "duration requirement.")
                        print(f"Campaign-aware discovery for '{campaign['name']}' "
                              f"({campaign['source']} requirements, "
                              f"{len(campaign['requirements'])} used; clips "
                              f"{min_len:g}-{max_len:g} s).", flush=True)
                        for note in campaign["notes"]:
                            print(f"Campaign: {note}", flush=True)
                    story.select(path, story_provider,
                                 title=(state.get("source_meta") or {}).get("title")
                                 or state.get("title") or "",
                                 min_len=min_len, max_len=max_len,
                                 max_clips=options["max_clips"],
                                 min_score=options["min_score"], progress=story_progress,
                                 campaign=campaign, topic=options["search"] or None)
                    try:
                        import visual_check
                        visual_check.annotate(path, Path(data["video"]))
                    except Exception as exc:   # never lose a selection over it
                        print(f"Visual check skipped: {exc}", flush=True)
                    # Minimum-three policy: below-threshold stories, then the
                    # rule-scored candidates, as lower-confidence suggestions.
                    import minimum_clips
                    minimum_clips.ensure_story(path, max_clips=options["max_clips"],
                                               min_len=min_len, max_len=max_len)
                    # A selection with unjudged parts (rate limit, network) is
                    # never final: the next Find clips judges the missing parts
                    # (judged parts come from story_cache.json at no cost).
                    status = ((read_json(selection_path).get("diagnostics") or {})
                              .get("status"))
                    if status in ("partial", "ai_failed"):
                        state["cache"].pop("selection", None)
                        print("Some parts were not judged; Find clips again later to "
                              "finish them (judged parts are reused).", flush=True)
                    else:
                        state["cache"]["selection"] = selection_key
                    save_project(path, state)
                elif (not resume or state["cache"].get("selection") != selection_key
                        or not segments_path.exists() or not selection_path.exists()):
                    score_clips.select(
                        path,
                        min_score=options["min_score"] if options["min_score"] is not None else 8.0,
                        max_clips=options["max_clips"],
                        preferred_len=options["preferred_len"], llm=options["llm"],
                        highlights=options["highlights"],
                        llm_provider=options["llm_provider"],
                        embed_model=options["embed_model"],
                        duration_mode=options["duration_mode"],
                        min_len=options["min_len"], max_len=options["max_len"],
                        aspect=options["aspect"], minimum=True)
                    state["cache"]["selection"] = selection_key
                    save_project(path, state)
                elif action == "prepare":
                    # A cached selection made before the minimum-three policy:
                    # Find clips adds suggestions once if it has fewer than
                    # three clips. Never on export (a pick refers to the user's
                    # own list) and never after the policy was applied, so
                    # clips the user deleted or edited stay as they are.
                    import minimum_clips
                    cached = read_json(selection_path) if selection_path.exists() else {}
                    minimum_clips.ensure_story(
                        path, max_clips=options["max_clips"],
                        min_len=cached.get("min_len") or options["min_len"],
                        max_len=(cached.get("max_len") or cached.get("max_duration")
                                 or options["max_len"]))

            state["selection"] = read_json(selection_path)
            apply_text_policy(path, options)
            observe_scenes(path, state, stage)
        if action == "prepare":
            state.update(status="review", stage="ready for review")
        else:
            stage("render preview" if preview else "render")
            data = read_json(path / "transcript.json")
            source = Path(data["video"]).resolve()
            section_source = str(data.get("source") or state["source"])
            if state.get("source_identity") and state["source_identity"] != file_identity(source):
                raise ValueError("Source video changed since transcription. Find clips again before rendering.")
            segments = validate_segments(read_json(path / "segments.json"), data["duration"])
            if not segments:
                stats = state.get("selection") or {}
                low = stats.get("score_min")
                high = stats.get("score_max")
                score = stats.get("min_score", options["min_score"] or 8.0)
                # Why the minimum-three policy could not add suggestions either.
                limitation = (stats.get("fallback") or {}).get("limitation") or ""
                if stats.get("mode") == "story":
                    found = stats.get("candidates") or 0
                    diag = stats.get("diagnostics") or {}
                    cause = {
                        "ai_failed": "The AI judge did not answer for any part of the video.",
                        "partial": f"The AI judge failed on {diag.get('parts_failed')} of "
                                   f"{diag.get('parts')} parts.",
                        "empty": "The AI judge read every part and found no moments.",
                        "all_rejected": f"All {diag.get('raw_moments')} moments were "
                                        "rejected (see Discovery details).",
                    }.get(diag.get("status"), "")
                    if cause:
                        raise ValueError(f"Story mode has no clips to render. {cause} "
                                         + (f"{limitation} " if limitation else "")
                                         + " ".join(stats.get("warnings") or [])[:400])
                    raise ValueError(
                        f"Story mode found {found} complete stor{'y' if found == 1 else 'ies'}"
                        f" but none reached the quality floor ({stats.get('floor')}). "
                        + (" ".join(x for x in [cause,
                                                " ".join(stats.get("warnings") or [])[:400]]
                                    if x)
                           or "The video may have no stand-alone story moments."))
                range_text = (f"Candidate scores {low:.1f}-{high:.1f}. "
                              if low is not None else "No candidates were found. ")
                raise ValueError(f"{range_text}No clips reached {score:.1f}. "
                                 + (f"{limitation} " if limitation else "")
                                 + "Lower the minimum score or run this project with "
                                 "--action prepare to review the range.")
            # Assign stable IDs before subset selection so names do not shift.
            segments = [{**s, "id": f"{i:03}"} for i, s in enumerate(segments, 1)]
            segments = score_clips.pick_segments(segments, pick)
            if transcription.should_refine(data, transcription.plan(options)):
                # Caption transcripts: exact Whisper word timing for just the
                # clips being rendered (cached per range).
                stage("transcribe clips")
                runtime = transcription.Runtime(transcription.plan(options))
                state.setdefault("transcription", {}).update(refine=runtime.info())
                def refine_progress(done, total):
                    state["progress"] = {"stage": "transcribe clips", "done": done,
                                         "total": total, "detail": f"clip range {done}/{total}"}
                    save_project(path, state)
                data, refined = transcription.refine(
                    path, data, [(float(s["start"]) - 2.0, float(s["end"]) + 2.0)
                                 for s in segments],
                    runtime, save=lambda d: atomic_json(path / "transcript.json", d),
                    progress=refine_progress)
                runtime.release()
                stage("render preview" if preview else "render")
            if options.get("clip_mode") == "story":
                # Boundaries were chosen on caption timing; keep whole words and
                # sentences, inside the story limits, in the timing used for
                # captions (exact when refined).
                segments = [snap_to_words(s, data.get("words") or [],
                                          min(options["max_len"], SHORTS_MAX_SECONDS),
                                          min_len=options["min_len"],
                                          duration=data.get("duration"))
                            for s in segments]
            # Captions and SRT use the Roman Hinglish display transcript;
            # transcript.json keeps Whisper's original words.
            caption_words = hinglish.display_words(
                path, data, ranges=[(float(s["start"]) - 2.0, float(s["end"]) + 2.0)
                                    for s in segments],
                converter=text_converter(path, options))
            out = path / ("previews" if preview else "clips")
            out.mkdir(exist_ok=True)
            brand = branding.load_brand(options["brand"]) if options["brand"] else None
            logo_identity = file_identity(brand["logo"]) if brand and brand["logo"] else None
            # Phase 13: a project linked to a campaign renders with the campaign's
            # edit & brand settings (aspect, resolution, logo, on-screen text).
            campaign_plan = None
            render_campaign = campaign_for(state) if state.get("campaign") else None
            if render_campaign is not None:
                import campaign_render
                campaign_plan = campaign_render.render_plan(render_campaign["id"])
                options = {**options, "aspect": campaign_plan["aspect"]}
                print(f"Campaign render for '{render_campaign['name']}': "
                      f"{campaign_plan['aspect']}"
                      f"{' ' + 'x'.join(map(str, campaign_plan['size'])) if campaign_plan['size'] else ''}"
                      f", logo {'on' if campaign_plan['logo'] else 'off'}, "
                      f"{len(campaign_plan['overlays'])} text overlay(s).", flush=True)
            campaign_key = ([campaign_plan["campaign_id"], campaign_plan["digest"],
                             (campaign_plan["logo"] or {}).get("sha256")]
                            if campaign_plan else None)
            render_from_sections = bool(
                (state.get("source_meta") or {}).get("render_from_sections")
                or data.get("render_from_sections"))
            cached_full = (sections.find_full_source(path)
                           if render_from_sections else None)
            if cached_full is not None:
                print(f"Using cached full source: {cached_full.name}", flush=True)
                render_from_sections = False
                source = cached_full
            section_plan = {}
            if render_from_sections:
                groups = sections.plan_sections(
                    segments, data.get("duration") or 0)
                for group_index, group in enumerate(groups, 1):
                    for clip_index in group["clips"]:
                        section_plan[clip_index] = (group_index, group)
                W, H = None, None
            else:
                W, H = render_clips.ffprobe_dims(source)
            stream_args = None
            if options["layout"] == "stream":
                stream_args = {"split": options["split_ratio"],
                               "framing": options["gameplay_framing"],
                               "gameplay_x": options["gameplay_x"],
                               "facecam": ([options["facecam"][k] for k in "xywh"]
                                           if options["facecam"] else None)}
                if not options["facecam"] and not render_from_sections:
                    import gamelayout
                    try:
                        stream_args["project_facecam"] = gamelayout.project_facecam(
                            source, float(data.get("duration") or 0), path)
                    except Exception as exc:
                        print(f"Facecam detection over the whole video failed ({exc}); "
                              "each clip is checked on its own.", flush=True)
            # Gaming Shorts: a streamer webcam anywhere in the video means every
            # vertical clip is the stacked layout (render_clips.render).
            gaming_cam = None
            if options["aspect"] == "9:16" and options["layout"] == "single":
                import gamelayout
                try:
                    duration_s = float(data.get("duration") or 0)
                    gaming_cam = (gamelayout.cached_facecam(path) if render_from_sections
                                  or duration_s <= 0 else
                                  gamelayout.project_facecam(source, duration_s, path))
                except Exception as exc:     # noqa: BLE001 - each clip still checks itself
                    print(f"Facecam detection over the whole video failed ({exc}); "
                          "each clip is checked on its own.", flush=True)
            key_options = ({k: v for k, v in options.items() if k not in STREAM_KEYS}
                           if options["layout"] != "stream" else options)
            loaded_sections = {}
            failed_sections = {}
            render_errors = []
            state["render_errors"] = render_errors
            outputs = []
            for i, segment in enumerate(segments, 1):
                stage(f"{'preview' if preview else 'render'} {i}/{len(segments)}")
                too_long = segment.get("boundary_problem") or length_problem(segment, options)
                if too_long:              # never export over the hard limit
                    print(f"Clip {segment['id']}: {too_long}", flush=True)
                    render_errors.append({"clip": segment["id"], "error": too_long,
                                          **({"needs_review": True}
                                             if options.get("clip_mode") == "story" else {})})
                    save_project(path, state)
                    continue
                story_limits = None
                clip_tighten = options["tighten"]
                if options.get("clip_mode") == "story":
                    story_limits = (float(options["min_len"] or 0),
                                    float(boundaries.ceiling(options.get("max_len"),
                                                             options.get("aspect"))))
                    if clip_tighten:
                        keeps = tighten.plan_cuts(caption_words, float(segment["start"]),
                                                  float(segment["end"]))
                        if sum(b - a for a, b in keeps) < story_limits[0] + RENDER_MARGIN:
                            # cutting pauses would take the story under its minimum
                            print(f"Clip {segment['id']}: not tightened; it would drop "
                                  f"below the {story_limits[0]:g} s minimum.", flush=True)
                            clip_tighten = False
                render_source = source
                source_offset = 0.0
                section_key = None
                group_index = None
                if render_from_sections:
                    group_index, group = section_plan[i - 1]
                    source_offset = float(group["start"])
                    section_key = digest([
                        section_source, group["start"], group["end"],
                        sections.SECTION_VERSION])
                key = digest([segment, data["words"], file_identity(source),
                              key_options, brand, logo_identity, preview,
                              source_offset, section_key,
                              hinglish.POLICY_VERSION, render_clips.RENDER_VERSION]
                             + ([campaign_key] if campaign_key else []))
                cached = state["renders"].get(key)
                expected_suffixes = [".mp4", ".srt"] if preview else [".mp4", ".srt", ".png", ".meta.json"]
                if resume and cached and all(Path(cached).with_suffix(ext).is_file() for ext in expected_suffixes):
                    outputs.append(cached)
                    continue
                if render_from_sections:
                    if group_index in failed_sections:
                        render_errors.append(
                            {"clip": segment["id"],
                             "error": failed_sections[group_index]})
                        continue
                    loaded = loaded_sections.get(group_index)
                    if loaded is None:
                        try:
                            render_source = sections.ensure_section(
                                section_source, path, group_index,
                                group["start"], group["end"])
                            W, H = render_clips.ffprobe_dims(render_source)
                            loaded_sections[group_index] = (
                                render_source, W, H)
                        except ingest.SectionDownloadTimeout as exc:
                            print(f"Section download stalled: {exc}", flush=True)
                            problem = ingest.full_download_problem(
                                path, (state.get("source_meta") or {}).get("estimated_size"))
                            if problem:
                                # Never fill the disk with a multi-hour video
                                # for a few clips: say why and stop here.
                                message = (f"{exc} Not falling back to the whole "
                                           f"video: {problem}. The other clips "
                                           "continue; retry this one later.")
                                print(message, flush=True)
                                applog.warning("render.section", message,
                                               clip=segment["id"])
                                failed_sections[group_index] = message
                                render_errors.append({"clip": segment["id"],
                                                      "error": message})
                                save_project(path, state)
                                continue
                            print("Downloading the full source once and "
                                  "rendering from it instead.", flush=True)
                            source = sections.ensure_full_source(
                                section_source, path)
                            render_from_sections = False
                            source_offset = 0.0
                            section_key = None
                            W, H = render_clips.ffprobe_dims(source)
                            render_source = source
                            key = digest([
                                segment, data["words"],
                                file_identity(source), key_options, brand,
                                logo_identity, preview, source_offset,
                                section_key, hinglish.POLICY_VERSION, render_clips.RENDER_VERSION]
                                + ([campaign_key] if campaign_key else []))
                        except (Exception, SystemExit) as exc:
                            failed_sections[group_index] = str(exc)
                            render_errors.append(
                                {"clip": segment["id"], "error": str(exc)})
                            save_project(path, state)
                            continue
                    else:
                        render_source, W, H = loaded
                try:
                    output = render_clips.render({**segment, "id": segment["id"] + "-" + key[:8]}, caption_words, render_source, W, H, path,
                        options["aspect"], out_dir=out, style=options["style"],
                        do_tighten=clip_tighten, loudnorm=options["loudnorm"], preview=preview,
                        duration_limits=story_limits,
                        brand=brand, layout=(options["layout"] if options["layout"] != "stream"
                                             or options["aspect"] == "9:16" else "single"),
                        centers=options["centers"],
                        caption=options["caption"], source_offset=source_offset,
                        framing_mode=options["framing"],
                        stream=(stream_args if options["aspect"] == "9:16" else None),
                        gaming_facecam=gaming_cam,
                        **(campaign_render_args(campaign_plan, render_campaign, segment)
                           if campaign_plan else {}))
                except render_clips.LayoutError as exc:
                    # the gaming layout could not be built: nothing exported
                    print(f"Clip {segment['id']}: {exc}", flush=True)
                    render_errors.append({"clip": segment["id"], "error": str(exc),
                                          "needs_review": True})
                    save_project(path, state)
                    continue
                except render_clips.DurationError as exc:
                    # the encoded file missed the story limits: nothing exported
                    print(f"Clip {segment['id']}: {exc}", flush=True)
                    render_errors.append({"clip": segment["id"], "error": str(exc),
                                          "needs_review": True})
                    save_project(path, state)
                    continue
                except (Exception, SystemExit) as exc:
                    if not render_from_sections:
                        raise
                    render_errors.append(
                        {"clip": segment["id"], "error": str(exc)})
                    save_project(path, state)
                    continue
                state["renders"][key] = str(output)
                outputs.append(str(output))
                save_project(path, state)
            state["last_outputs"] = outputs
            if render_errors:
                message = f"{len(render_errors)} clip(s) failed to render."
                if not outputs:
                    raise ValueError(message + " Sections stay cached for retry.")
                state.update(status="failed", stage="render incomplete",
                             error=message + " Successful clips were kept.")
                save_project(path, state)
                return state
            if render_from_sections and not preview:
                sections.cleanup_sections(path)
            state.update(status="review" if preview else "complete", stage="preview ready" if preview else "complete")
        save_project(path, state)
        finish_stage()
        applog.info("job.run", f"{action} finished: {state['status']}",
                    outputs=len(state.get("last_outputs") or []) or None)
        return state
    except (Exception, SystemExit) as exc:
        applog.error(STAGE_OPERATIONS.get(str(current["name"] or "").split(" ")[0], "stage"),
                     f"{current['name'] or 'job'} failed", exc=exc,
                     stage=current["name"], event="failed",
                     seconds=round(time.time() - current["started"], 2))
        state.update(status="failed", error=str(exc), stage=state.get("stage", "failed"))
        save_project(path, state)
        raise


def _clock(seconds):
    seconds = int(max(0, seconds))
    hours, rest = divmod(seconds, 3600)
    return f"{hours}:{rest // 60:02}:{rest % 60:02}" if hours else f"{rest // 60}:{rest % 60:02}"


def caption_transcript(path, state, source, url, meta, duration, runtime):
    """Caption transcript dict for a URL, or (None, reason why not)."""
    tracks = meta.get("captions")
    if not tracks:
        return None, "YouTube reported no caption tracks for this video"
    try:
        local = float(ingest.probe_source(str(source)).get("duration") or 0) or None
    except (OSError, ValueError, subprocess.SubprocessError):
        local = None
    return transcription.caption_transcript(
        path, url, source, local or duration, tracks, runtime)


def run_batch(sources, root, options, runner=None, **kwargs):
    if not isinstance(sources, list) or not sources or any(not isinstance(s, str) for s in sources):
        raise ValueError("Batch input must be a non-empty JSON list of video paths or URLs.")
    results = []
    for source in sources:
        state = create_project(root, source, options)
        path = project_path(root, state["id"])
        try:
            result = (runner or run_project)(path, **kwargs)
            results.append({"id": state["id"], "source": source, "status": result["status"]})
        except (Exception, SystemExit) as exc:
            results.append({"id": state["id"], "source": source, "status": "failed", "error": str(exc)})
    return results
