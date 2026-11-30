"""Story-based clip selection (clip mode "story").

Instead of scoring loud or keyword-dense windows, the AI judge reads the
whole transcript in order - in chunks of about five minutes, carrying a
running "story so far" summary so every chunk is understood in context - and
proposes complete narrative sequences: a challenge, an unexpected event, a
funny situation, a conflict, a reaction, a satisfying payoff. Each proposal is
a range of numbered transcript sentences with scores for hook, context,
middle, payoff, coherence and engagement.

Chopify then:
* checks the ranges against the real timestamps (sentence-aligned starts and
  ends), keeps clips between ``min_len`` and the 120 s Shorts limit
  (trimming from the front so the payoff is never cut);
* penalises dead air (long silences inside the clip); the share of time the
  scene classifier labelled as non-gameplay is recorded but does not lower
  the score while scene detection is in observation mode;
* removes overlapping and duplicate stories (time overlap or same text);
* selects adaptively: never below an absolute quality floor
  (``STORY_FLOOR``), otherwise everything within ``RELATIVE_MARGIN`` of the
  best story, up to the usual number of clips for the video's length -
  so one fixed threshold cannot reject every story of a decent video.

High recall (prompt version 4): the judge is asked to list every moment a
viewer could enjoy, with honest scores, instead of "none rather than weak
ones"; Chopify's single threshold decides. Gaming commentary is mostly short
exclamations, so each transcript line is marked when the audio is clearly
louder than usual (``!``/``!!``, from the cached audio timeline) and long
stretches without speech are shown, so action with little narration is not
invisible. No visual analysis is used here; the selection records which
signals were available.

Long-form stories (prompt version 8): clips must last at least the
project's minimum (75 s for gaming story projects) and at most its maximum
(120 s). The judge gives each story's natural range (setup to payoff), the
wider range that still belongs to the SAME story (build-up and aftermath) and
its beats (setup, main event, reaction, payoff). A story shorter than the
minimum is expanded only inside that related range - never with unrelated
footage - and rejected with the reason when even the related range is too
short. A story is never trimmed past its setup or payoff to fit the maximum.
Starts on a continuation ("and", "but"...) move back to the sentence it
continues; an end on a dangling word ("and", "the"...) moves forward. Parts
are long enough (``CHUNK_SECONDS``) and overlap enough (``OVERLAP_SECONDS`` =
the 120 s maximum) that every story up to the maximum lies wholly inside at
least one part, so stories crossing a part border are still found.

Complete clips: a clip whose loudest moment is right at its start (the event
already under way) gets lead-in from its related build-up; a clip whose
action is still loud right after its end is extended up to
``ACTION_TAIL_MAX`` seconds. Stories the judge itself rates as incomplete
(completeness or payoff too low) or without a main event are rejected. Every rejection is recorded with its reason in selection.json, and
valid stories below the threshold are kept there for review.

Judgements are cached in ``story_cache.json`` (per chunk, model and prompt
version), so selecting again costs no AI calls. When no AI judge is
available the caller falls back to the automatic scoring mode.
"""
import hashlib
import json
import re
import time
from pathlib import Path

import applog
import boundaries
import highlights

VERSION = 3
PROMPT_VERSION = 8
DEFAULT_MIN = 75               # gaming story clips: 75-120 s
DEFAULT_MAX = 120
LEAD_IN_MAX = 8.0
ACTION_TAIL_MAX = 6.0
LOUD_DB = 6.0                  # audio this far above the local baseline = action
SILENCE_NOTE = 6.0             # show gaps without speech at least this long
MIN_COMPLETENESS = 4           # judge's coherence score below this: incomplete
MIN_PAYOFF = 3
STRONG_SCORE = 7.5
REVIEW_KEEP = 40
EVALUATIVE = re.compile(r"\b(transcript|commentary|no (clear|suitable|distinct)|"
                        r"self.contained|repetitive|fragmented)\b", re.I)
CHUNK_SECONDS = 360.0
OVERLAP_SECONDS = 120.0        # = the longest clip: no story is split by a border
CONTINUES = re.compile(r"^(and|but|so|because|cause|cuz|then|which|or|that|to|of)\b", re.I)
DANGLING = re.compile(r"\b(and|but|so|because|the|a|an|to|of|with|like|if|or)$", re.I)
MAX_SENTENCE_SECONDS = 20.0
STORY_FLOOR = 5.0
RELATIVE_MARGIN = 2.5
SHORTS_MAX = boundaries.SHORTS_MAX
TYPES = ("challenge", "unexpected", "funny", "conflict", "reaction", "payoff", "reveal",
         "skill", "story")
WEIGHTS = {"hook": 0.22, "context": 0.12, "middle": 0.14, "payoff": 0.24,
           "coherence": 0.16, "engagement": 0.12}
CACHE_FILE = "story_cache.json"

SYSTEM_TEMPLATE = """You are the story editor for a channel that turns gaming and
entertainment videos into {min_len}-{max_len} second vertical clips. Viewers stay when a clip
follows one situation from its start to its outcome.

Read the whole part and list EVERY situation that can work as a stand-alone clip:
building up to and doing a mission, a robbery and the escape, a car chase from start to
getaway or arrest, discovering something unexpected, a crash or fail and the reaction, an
unexpected attack, a funny or meaningful character interaction, completing a challenge,
a plane or helicopter sequence. Gaming commentary is mostly short exclamations ("oh my
gosh", "wait", "what?"): that is normal. Judge the EVENT the reactions describe, not how
polished the speech is; a gameplay sequence with little talking can still be a story.
Lines marked ! or !! were clearly louder than usual (shouting, crashes, gunfire);
"(no speech ...)" lines are gameplay without narration.

LENGTH IS CHOPIFY'S JOB, NOT YOURS: Chopify turns each situation into a {min_len}-{max_len}
second clip from the ranges you give, using only that situation's own build-up and
aftermath. So think in SITUATIONS, not single lines: follow one situation (a mission, a
chase, a heist, an interaction, a flight) from where it starts to where it is resolved
and give that whole range. NEVER leave a situation out because of its length, because
the commentary is chaotic or because it is not perfectly self-contained - list it and
score it honestly. Never add unrelated chatter, other events or repeated gameplay.

For each story give sentence numbers:
- first: where the situation begins - the setup a stranger needs (what is going on and
  why), not the middle of an event, a sentence or a conversation;
- last: where it is resolved - after the event AND the streamer's reaction or the
  outcome, not before the event ends or mid-conversation;
- related_first / related_last: the widest range that still belongs to the SAME
  situation (earlier build-up, later aftermath) - often wider than first-last;
- beats: the sentence numbers of the setup, the main event, the reaction and the payoff
  (the outcome or resolution).
Give each *_score from 0 to 10 honestly (quality, not a sentence number): most material
is 3-6, 8+ is rare. middle_score = how strong and interesting the event is;
coherence_score = how complete it is (setup, development, event, reaction, payoff).
List 2 to 5 stories for this part, best first, including moderate ones (4+): Chopify
compares all parts of the video and keeps the best. A gameplay part almost always has
at least one situation. Return none only when the part really has nothing (menus,
loading, silence, sponsor reads). Use only sentence numbers
that are shown. Also summarise what HAPPENS IN THE VIDEO in this part in one or two
sentences - the events, places and people, never a verdict about the transcript, clips
or length (it is the context for later parts)."""


def system_prompt(min_len=DEFAULT_MIN, max_len=DEFAULT_MAX, campaign=False):
    text = SYSTEM_TEMPLATE.format(min_len=f"{float(min_len):g}", max_len=f"{float(max_len):g}")
    return text + CAMPAIGN_ADDENDUM if campaign else text


SYSTEM = SYSTEM_TEMPLATE.format(min_len=DEFAULT_MIN, max_len=DEFAULT_MAX)

# Deliberately not "strict": Groq's strict mode refuses the whole answer
# (HTTP 400 "Failed to validate JSON") when one field misses the schema, so
# the schema goes into the prompt and Chopify validates and repairs answers.
SCHEMA = {
    "type": "object",
    "required": ["summary", "stories"],
    "properties": {
        "summary": {"type": "string"},
        "stories": {"type": "array", "items": {
            "type": "object",
            "required": ["title", "type", "first", "last", "related_first", "related_last",
                         "beats", "hook_line", "why", "hook_score",
                         "context_score", "middle_score", "payoff_score", "coherence_score",
                         "engagement_score"],
            "properties": {
                "title": {"type": "string"},
                "type": {"type": "string", "description": " | ".join(TYPES)},
                "first": {"type": "integer", "description": "number of the first sentence"},
                "last": {"type": "integer", "description": "number of the last sentence"},
                "related_first": {"type": "integer", "description": "earliest sentence of the same story"},
                "related_last": {"type": "integer", "description": "latest sentence of the same story"},
                "beats": {"type": "object", "properties": {
                    "setup": {"type": "integer"}, "event": {"type": "integer"},
                    "reaction": {"type": "integer"}, "payoff": {"type": "integer"}}},
                "hook_line": {"type": "string"}, "why": {"type": "string"},
                "hook_score": {"type": "integer", "description": "0-10: how strongly the first line grabs a stranger"},
                "context_score": {"type": "integer", "description": "0-10: can a stranger follow it"},
                "middle_score": {"type": "integer", "description": "0-10: does the middle keep building"},
                "payoff_score": {"type": "integer", "description": "0-10: how satisfying the ending is"},
                "coherence_score": {"type": "integer", "description": "0-10: is it one complete story"},
                "engagement_score": {"type": "integer", "description": "0-10: would people watch and share it"}}}}}}


# Campaign-aware discovery (Phase 12): the same story pass, told about the
# campaign's requirements. Only used when a project is linked to a campaign;
# normal projects keep the prompts, schema and cache keys above unchanged.
CAMPAIGN_PROMPT_VERSION = 2
CAMPAIGN_WEIGHTS = {"story": 0.5, "relevance": 0.35, "coverage": 0.15}
CAMPAIGN_ADDENDUM = """

This video is clipped for a specific CAMPAIGN (described in the message). Campaign fit
is rated SEPARATELY from story quality: still list every good moment, and give a low
campaign_score to one that does not fit. Only set excluded when the clip shows
something the campaign forbids. Requirements about posting, captions, tags or
engagement are checked later and are never a reason to leave a moment out. For each
story also give:
- campaign_score 0-10: how well it fits the campaign (0 = unrelated);
- matched: ids (C1, C2, ...) of campaign requirements this clip satisfies;
- unmet: ids of requirements that apply to clips but this clip does not satisfy;
- excluded: true if the clip shows something the campaign forbids or excludes;
- campaign_why: one sentence on why it fits (or not), citing the transcript;
- evidence: sentence numbers that show the campaign fit.
Never claim a requirement is met without transcript evidence. Only use ids shown."""
CAMPAIGN_SYSTEM = SYSTEM + CAMPAIGN_ADDENDUM
CAMPAIGN_FIELDS = {
    "campaign_score": {"type": "integer", "description": "0-10 fit with the campaign"},
    "matched": {"type": "array", "items": {"type": "string"}},
    "unmet": {"type": "array", "items": {"type": "string"}},
    "excluded": {"type": "boolean"},
    "campaign_why": {"type": "string"},
    "evidence": {"type": "array", "items": {"type": "integer"}},
}
CAMPAIGN_SCHEMA = json.loads(json.dumps(SCHEMA))
CAMPAIGN_SCHEMA["properties"]["stories"]["items"]["properties"].update(CAMPAIGN_FIELDS)
CAMPAIGN_SCHEMA["properties"]["stories"]["items"]["required"] += ["campaign_score", "matched",
                                                                   "unmet", "excluded",
                                                                   "campaign_why", "evidence"]


# --------------------------------------------------------------- transcript

def clean_words(words):
    """Strip spaces; drop immediate duplicates (same word, same start)."""
    out = []
    for w in words or []:
        text = str(w.get("word", "")).strip()
        if not text:
            continue
        if out and out[-1]["word"] == text and abs(out[-1]["start"] - float(w["start"])) < 0.05:
            continue
        out.append({"word": text, "start": float(w["start"]), "end": float(w["end"])})
    return out


def sentences(words, gap=1.2, max_seconds=MAX_SENTENCE_SECONDS):
    """Sentence list (start, end, text, words); very long ones are split."""
    import score_clips
    out = []
    for s in score_clips.sentenceize(clean_words(words), gap=gap):
        piece = []
        for w in s["words"]:
            if piece and w["end"] - piece[0]["start"] > max_seconds:
                out.append(piece)
                piece = []
            piece.append(w)
        if piece:
            out.append(piece)
    return [{"start": p[0]["start"], "end": p[-1]["end"],
             "text": " ".join(w["word"] for w in p), "words": p} for p in out]


def chunks(sents, size=CHUNK_SECONDS, overlap=OVERLAP_SECONDS):
    """[(first_index, last_index)] windows of ~size seconds that overlap."""
    if not sents:
        return []
    out, start = [], 0
    while start < len(sents):
        t0 = sents[start]["start"]
        end = start
        while end + 1 < len(sents) and sents[end + 1]["end"] - t0 <= size:
            end += 1
        out.append((start, end))
        if end >= len(sents) - 1:
            break
        nxt = end
        while nxt > start and sents[end]["end"] - sents[nxt]["start"] < overlap:
            nxt -= 1
        start = max(start + 1, nxt)
    return out


def _clock(t):
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02}:{t % 60:02}" if t >= 3600 else f"{t // 60}:{t % 60:02}"


def _rises(timeline, spans):
    """Loudest second minus the local baseline (dB) for each (start, end)."""
    import numpy as np
    rms = np.asarray(timeline.rms, dtype=float)
    base = np.maximum(float(np.median(rms)), np.asarray(timeline._baseline(), dtype=float))
    out = []
    for a, b in spans:
        lo = max(0, min(len(rms) - 1, int(a)))
        hi = max(lo + 1, min(len(rms), int(np.ceil(b))))
        out.append(float(np.max(rms[lo:hi] - base[lo:hi])))
    return out


def has_audio(timeline):
    return timeline is not None and len(getattr(timeline, "rms", [])) > 0


def audio_marks(sents, timeline):
    """({index: "!" or "!!"}, {index: note}) for the prompt.

    Marks are sentences where the audio is clearly louder than usual for this
    video (relative thresholds, from the cached per-second audio timeline);
    notes describe long stretches without speech before a sentence. Without
    an audio timeline only the speech gaps are noted."""
    gaps = {i: sents[i]["start"] - sents[i - 1]["end"] for i in range(1, len(sents))
            if sents[i]["start"] - sents[i - 1]["end"] >= SILENCE_NOTE}
    if not has_audio(timeline) or not sents:
        return {}, {i: f"(no speech for {g:.0f} s)" for i, g in gaps.items()}
    import numpy as np
    rises = _rises(timeline, [(s["start"], s["end"]) for s in sents])
    one = max(LOUD_DB, float(np.percentile(rises, 92)))
    two = max(LOUD_DB + 4.0, float(np.percentile(rises, 98.5)))
    marks = {i: ("!!" if r >= two else "!") for i, r in enumerate(rises) if r >= one}
    loud = _rises(timeline, [(sents[i - 1]["end"], sents[i]["start"]) for i in gaps])
    notes = {i: f"(no speech for {g:.0f} s{'; loud action audio' if r >= one else ''})"
             for (i, g), r in zip(gaps.items(), loud)}
    return marks, notes


def chunk_prompt(sents, first, last, title, so_far, campaign=None, marks=None, topic=None):
    flags, notes = marks or ({}, {})
    lines = []
    for i in range(first, last + 1):
        if i in notes and i > first:
            lines.append(notes[i])
        flag = f" {flags[i]}" if i in flags else ""
        lines.append(f"[{i}] ({_clock(sents[i]['start'])}){flag} {sents[i]['text']}")
    context = " ".join(so_far[-6:]) or "This is the start of the video."
    block = ""
    if campaign is not None:
        import campaign_context
        block = campaign_context.prompt_block(campaign) + "\n\n"
    if topic:
        block += (f"The user is especially interested in: {str(topic)[:200]}. Prefer such "
                  "moments, but still list other strong moments.\n\n")
    return (block + f"Video title: {title or 'unknown'}\n"
            f"What happened before this part: {context}\n\n"
            f"Transcript sentences {first}-{last}:\n" + "\n".join(lines))


# ------------------------------------------------------------------ AI pass

def _load_cache(path):
    try:
        data = json.loads((path / CACHE_FILE).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(path, cache):
    target = path / CACHE_FILE
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    temp.replace(target)


def judge_chunks(path, provider, sents, title, progress=None, sleep=time.sleep,
                 campaign=None, marks=None, topic=None, report=None,
                 min_len=DEFAULT_MIN, max_len=DEFAULT_MAX, should_stop=None):
    """Run the AI pass over every chunk. Returns (proposals, warnings).

    ``report`` (a list), when given, receives one entry per part: its time
    range, whether it came from the cache, and its status - "stories",
    "empty" (the AI found nothing), "failed" (no answer) or "malformed"."""
    import llm as llm_mod
    path = Path(path)
    cache = _load_cache(path)
    so_far, proposals, warnings = [], [], []
    stop_reason = []
    user_stop = should_stop
    should_stop = (lambda: bool(stop_reason) or bool(user_stop and user_stop()))
    parts = chunks(sents)
    for n, (first, last) in enumerate(parts, 1):
        prompt = chunk_prompt(sents, first, last, title, so_far, campaign, marks, topic)
        # Keyed on this part's own text (not the running summary): one failed
        # call must not invalidate every later part's cached answer.
        own = chunk_prompt(sents, first, last, title, [], None, marks, topic)
        parts_key = [provider.label, PROMPT_VERSION, own, float(min_len), float(max_len)]
        if campaign is not None:          # campaign answers never mix with normal ones
            parts_key += ["campaign", CAMPAIGN_PROMPT_VERSION, campaign["digest"]]
        key = hashlib.sha256(json.dumps(parts_key).encode("utf-8")).hexdigest()[:24]
        system = system_prompt(min_len, max_len, campaign is not None)
        schema = CAMPAIGN_SCHEMA if campaign else SCHEMA
        result = cache.get(key)
        cached = result is not None
        if result is None and should_stop and should_stop():
            # The provider is rate limited: do not call it again for every
            # remaining part; they stay unjudged and resume next time.
            result = None
        elif result is None:
            for attempt in range(2):
                try:
                    if getattr(provider, "accepts_hints", False):
                        result = provider.chat_json(system, prompt, schema=schema,
                                                    reasoning="low", max_output_tokens=4000)
                    else:
                        result = provider.chat_json(system, prompt, schema=schema)
                    break
                except llm_mod.LLMError as exc:
                    long_wait = _long_rate_limit(exc)
                    if attempt or long_wait:
                        warnings.append(f"Part {n} ({_clock(sents[first]['start'])}) was "
                                        f"not judged: {exc}")
                        if long_wait:
                            stop_reason.append(str(exc))
                        break
                    sleep(30)              # often a per-minute rate limit
            if isinstance(result, dict):
                cache[key] = result
                _save_cache(path, cache)
        if progress:
            progress(n, len(parts))
        entry = {"part": n, "start": round(sents[first]["start"], 2),
                 "end": round(sents[last]["end"], 2), "sentences": [first, last],
                 "cached": cached, "stories": 0}
        if report is not None:
            report.append(entry)
        if not isinstance(result, dict):
            entry["status"] = "failed" if result is None else "malformed"
            if result is not None:
                warnings.append(f"Part {n} ({_clock(sents[first]['start'])}): the AI "
                                "answer was not usable.")
            continue
        stories = result.get("stories")
        if stories is not None and not isinstance(stories, list):
            warnings.append(f"Part {n} ({_clock(sents[first]['start'])}): the AI's stories "
                            "were not a list.")
            stories = []
        for story in stories or []:
            if isinstance(story, dict):
                proposals.append({**story, "chunk": [first, last], "part": n})
                entry["stories"] += 1
        entry["status"] = "stories" if entry["stories"] else "empty"
        entry["summary"] = str(result.get("summary") or "")[:300]
        # Only parts that produced stories feed the "story so far": a summary
        # of an empty part is usually a verdict ("repetitive commentary, no
        # clear event") that made the judge reject every later part too
        # (seen on a real 69-minute GTA video: same part, 0 vs 5 moments).
        if entry["stories"] and not EVALUATIVE.search(entry["summary"]):
            so_far.append(f"[{_clock(sents[first]['start'])}] {entry['summary']}")
    if stop_reason:
        unjudged = sum(1 for r in (report or []) if r.get("status") == "failed")
        warnings.append(f"Stopped calling the AI after a long rate limit; {unjudged} part(s) "
                        "wait for the next Find clips (judged parts are kept).")
    return proposals, warnings


def _long_rate_limit(exc):
    """True when the provider asks to wait minutes, not seconds: retrying
    every part would only burn requests."""
    text = str(exc).lower()
    m = re.search(r"wait about (\d+)\s*s", text) or re.search(r"try again in (\d+)m", text)
    if m:
        value = int(m.group(1))
        return value >= 60 or "try again in" in m.group(0)
    return "rate limit" in text and ("daily" in text or "per day" in text or "tpd" in text)


# -------------------------------------------------------------- candidates

def _score(parts):
    return round(sum(WEIGHTS[k] * max(0.0, min(10.0, float(parts.get(k) or 0)))
                     for k in WEIGHTS), 2)


def dead_air(words, start, end, gap=2.0):
    """Share of the clip spent in silences longer than ``gap`` seconds."""
    inside = [w for w in words if start <= w["start"] < end]
    if not inside:
        return 1.0
    silent = max(0.0, inside[0]["start"] - start) + max(0.0, end - inside[-1]["end"])
    for a, b in zip(inside, inside[1:]):
        if b["start"] - a["end"] > gap:
            silent += b["start"] - a["end"]
    return round(min(1.0, silent / max(1e-6, end - start)), 3)


def non_gameplay(scene_list, start, end):
    """Share of the clip labelled as a break screen (starting soon, BRB, menu...)."""
    if not scene_list:
        return 0.0
    import scenes
    bad = 0.0
    for s in scene_list:
        if s.get("label") in scenes.NON_GAMEPLAY:
            bad += max(0.0, min(end, s["end"]) - max(start, s["start"]))
    return round(bad / max(1e-6, end - start), 3)


def build(proposal, sents, words, scene_list, min_len=15.0, max_len=SHORTS_MAX,
          duration=None, campaign=None, timeline=None):
    """One validated candidate segment from an AI proposal, or None."""
    return build_checked(proposal, sents, words, scene_list, min_len, max_len, duration,
                         campaign, timeline)[0]


def _loud(timeline, a, b):
    """Loudest second in [a, b) above the local baseline (dB), or None."""
    if not has_audio(timeline) or b <= a:
        return None
    return _rises(timeline, [(a, b)])[0]


def _int(value):
    try:
        if isinstance(value, bool):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def build_checked(proposal, sents, words, scene_list, min_len=15.0, max_len=SHORTS_MAX,
                  duration=None, campaign=None, timeline=None):
    """(candidate, None) or (None, reason it was rejected).

    Boundaries are whole transcript sentences, always inside the part the
    judge read. From the judge's range: a start on a continuation moves back,
    an end on a dangling word moves forward, lead-in is added when the loudest
    moment is right at the start, the end is extended while the action is
    still loud; then a story shorter than ``min_len`` grows only inside its
    related range (build-up first, then aftermath) and one longer than the
    limit loses lead-in before its setup or aftermath after its payoff -
    never the setup, event or payoff themselves."""
    first, last = _int(proposal.get("first")), _int(proposal.get("last"))
    if first is None or last is None:
        return None, "no valid sentence numbers"
    lo, hi = proposal.get("chunk") or (0, len(sents) - 1)
    hi = min(hi, len(sents) - 1)
    if not (lo <= first <= last <= hi):
        return None, (f"sentence numbers {first}-{last} are outside the part the AI was "
                      f"shown ({lo}-{hi})")
    parts = {}
    for k in WEIGHTS:
        try:
            value = float(proposal.get(f"{k}_score", proposal.get(k)))
        except (TypeError, ValueError):
            return None, f"no valid {k} score"
        if not 0 <= value <= 10:
            return None, f"{k} score {value:g} is not 0-10"     # e.g. a sentence number
        parts[k] = int(round(value))
    if parts["coherence"] < MIN_COMPLETENESS or parts["payoff"] < MIN_PAYOFF:
        return None, (f"incomplete story: the AI rated completeness {parts['coherence']}/10 "
                      f"and payoff {parts['payoff']}/10")
    min_len = float(min_len or 0)
    limit = min(float(max_len or SHORTS_MAX), SHORTS_MAX)
    # related range: the judge's widest same-story range, inside the part
    rel_first, rel_last = _int(proposal.get("related_first")), _int(proposal.get("related_last"))
    rel_first = first if rel_first is None or not lo <= rel_first <= first else rel_first
    rel_last = last if rel_last is None or not last <= rel_last <= hi else rel_last
    beats_raw = proposal.get("beats") if isinstance(proposal.get("beats"), dict) else {}
    beats = {}
    for name in ("setup", "event", "reaction", "payoff"):
        n = _int(beats_raw.get(name))
        if n is not None and rel_first <= n <= rel_last:
            beats[name] = n
    if beats_raw and "event" not in beats:
        return None, "no main event: the AI gave no event sentence inside the story"
    notes = ["whole sentences"]
    flags = []
    original = [round(sents[first]["start"], 2), round(sents[last]["end"], 2)]
    # the story must include its own setup and payoff beats
    if beats.get("setup") is not None and beats["setup"] < first:
        first = beats["setup"]
        notes.append("start moved to the setup")
    end_beat = max([beats[b] for b in ("event", "reaction", "payoff") if b in beats],
                   default=None)
    if end_beat is not None and end_beat > last:
        last = end_beat
        notes.append("end moved to include the payoff")

    def length(a, b):
        return (sents[b]["end"] + 0.35) - max(0.0, sents[a]["start"] - 0.15)
    # natural boundaries: not on a continuation, not on a dangling word
    moved = 0
    while CONTINUES.match(sents[first]["text"].strip()) and first > rel_first and moved < 3:
        first -= 1
        moved += 1
    if moved:
        notes.append("start moved back: the first sentence continued an earlier one")
    if CONTINUES.match(sents[first]["text"].strip()):
        flags.append("starts on a continuation")
    moved = 0
    while DANGLING.search(sents[last]["text"].strip()) and last < rel_last and moved < 3:
        last += 1
        moved += 1
    if moved:
        notes.append("end moved forward: the last sentence was unfinished")
    if DANGLING.search(sents[last]["text"].strip()):
        flags.append("ends mid-sentence")
    # The event is already under way at the first sentence: add its build-up.
    if has_audio(timeline):
        head = _loud(timeline, sents[first]["start"], sents[first]["start"] + 2.0)
        body = _loud(timeline, sents[first]["start"], sents[last]["end"])
        if head is not None and body is not None and head >= LOUD_DB and head >= body - 0.5:
            added = 0.0
            while first > rel_first and added < LEAD_IN_MAX and \
                    length(first - 1, last) <= limit:
                added += sents[first]["start"] - sents[first - 1]["start"]
                first -= 1
            if added:
                notes.append(f"{added:.0f} s of build-up added: the event was already "
                             "under way")
    # Action still loud right after the last sentence: keep the outcome.
    if has_audio(timeline):
        tail = 0.0
        while last + 1 <= hi and tail < ACTION_TAIL_MAX and length(first, last + 1) <= limit:
            after = _loud(timeline, sents[last]["end"], sents[last]["end"] + 2.0)
            if after is None or after < LOUD_DB:
                break
            tail += sents[last + 1]["end"] - sents[last]["end"]
            last += 1
            rel_last = max(rel_last, last)
        if tail:
            notes.append(f"{tail:.0f} s added: the action was still going")
    natural = length(first, last)
    # Too short: grow inside the same story only (build-up, then aftermath).
    grown_back = grown_fwd = 0.0
    while length(first, last) < min_len:
        back = first > rel_first and length(first - 1, last) <= limit
        fwd = last < rel_last and length(first, last + 1) <= limit
        if not back and not fwd:
            break
        if back and (grown_back <= grown_fwd or not fwd):
            grown_back += sents[first]["start"] - sents[first - 1]["start"]
            first -= 1
        else:
            grown_fwd += sents[last + 1]["end"] - sents[last]["end"]
            last += 1
    if grown_back:
        notes.append(f"{grown_back:.0f} s of the same story's build-up added")
    if grown_fwd:
        notes.append(f"{grown_fwd:.0f} s of the same story's aftermath added")
    # Too long: drop lead-in before the setup, then aftermath after the
    # payoff - never the story itself.
    trimmed = 0
    keep_from = beats.get("setup", beats.get("event", last))
    keep_to = max([beats[b] for b in ("event", "reaction", "payoff") if b in beats],
                  default=first)
    while length(first, last) > limit and first < min(keep_from, last):
        first += 1
        trimmed += 1
    while length(first, last) > limit and last > max(keep_to, first):
        last -= 1
        trimmed += 1
    if trimmed:
        notes.append(f"{trimmed} sentence(s) of lead-in/aftermath removed to fit {limit:g} s")
    start = max(0.0, sents[first]["start"] - 0.15)
    end = sents[last]["end"] + 0.35
    if duration:
        end = min(end, float(duration))
    if end - start < min_len:
        related = length(rel_first, rel_last)
        return None, (f"too short: the complete story lasts {natural:.0f} s and its related "
                      f"build-up and aftermath reach only {min(related, end - start):.1f} s "
                      f"(minimum {min_len:g} s); not padded with unrelated footage")
    if sents[last]["end"] - start > limit:
        return None, (f"too long: {end - start:.0f} s even without lead-in and aftermath "
                      f"(limit {limit:g} s)")
    # only the padding after the last word may give way to the limit
    end = min(end, start + limit)
    kind = str(proposal.get("type") or "").strip().lower()
    proposal = {**proposal, "type": kind if kind in TYPES else "story"}
    base = _score(parts)
    air = dead_air(words, start, end)
    breaks = non_gameplay(scene_list, start, end)
    # Scene labels are informational only: the classifier is still in
    # observation mode (unvalidated on real gameplay), so it never lowers a score.
    penalty = round(min(3.0, max(0.0, air - 0.15) * 6), 2)
    overall = round(max(0.0, base - penalty), 2)
    # Completeness: the judge's completeness, context and payoff ratings and
    # how many story beats it could point to; lost lead-in or a doubtful
    # boundary costs a point each.
    structure = (sum(1 for b in ("setup", "event", "reaction", "payoff") if b in beats) / 4.0
                 if beats_raw else None)
    completeness = (0.4 * parts["coherence"] + 0.2 * parts["context"] + 0.2 * parts["payoff"]
                    + 2.0 * structure) if structure is not None else \
        (0.5 * parts["coherence"] + 0.25 * parts["context"] + 0.25 * parts["payoff"])
    completeness = round(max(0.0, completeness - (1.0 if trimmed else 0.0) - len(flags)), 1)
    text = " ".join(s["text"] for s in sents[first:last + 1])
    title = re.sub(r"\s+", " ", str(proposal.get("title") or "")).strip()[:90]
    loudness = _loud(timeline, start, end)
    beat_times = {b: round(sents[n]["start"] - start, 1) for b, n in beats.items()
                  if first <= n <= last}
    candidate = {
        "start": round(start, 2), "end": round(end, 2), "duration": round(end - start, 2),
        "hook": title or " ".join(text.split()[:8]),
        "overall": overall, "raw_score": base, "quality": overall,
        "reason": str(proposal.get("why") or "")[:400],
        "score_parts": {**{k: int(parts[k] or 0) for k in WEIGHTS},
                        "completeness": completeness,
                        "dead_air": air, "non_gameplay": breaks, "penalty": penalty},
        "breakdown": {"overall": overall, "completeness": completeness,
                      "hook": parts["hook"], "context": parts["context"],
                      "event": parts["middle"], "payoff": parts["payoff"],
                      "engagement": parts["engagement"],
                      "dead_air_penalty": penalty},
        "judge": {"verdict": "keep", "llm_score": base, "summary": str(proposal.get("why") or "")[:400],
                  "scores": {k: int(parts[k] or 0) for k in WEIGHTS}, "mode": "story"},
        "story": {"type": proposal.get("type"), "title": title,
                  "hook_line": str(proposal.get("hook_line") or "")[:200],
                  "sentences": [first, last], "text": text[:4000],
                  "beats": beat_times, "flags": flags,
                  "natural_seconds": round(natural, 1),
                  "related": [round(sents[rel_first]["start"], 2),
                              round(sents[rel_last]["end"], 2)]},
        "boundaries": {"mode": "story", "notes": notes + ["payoff kept"],
                       "original": original,
                       "audio": None if loudness is None else round(loudness, 1)},
        "evidence": {"transcript": True, "audio": loudness is not None,
                     "visual": None},
    }
    if campaign is not None:
        candidate = campaign_fit(candidate, proposal, sents, first, last, campaign)
        candidate["breakdown"]["campaign_relevance"] = candidate["campaign"]["relevance"]
        candidate["breakdown"]["ranking"] = candidate["overall"]
    return candidate, None


def campaign_fit(candidate, proposal, sents, first, last, campaign):
    """Campaign relevance, matched/unmet requirements and transcript evidence.

    Requirement ids are checked against the ids sent to the AI; evidence is
    the real transcript sentences inside the clip that the AI cited (never
    the AI's own wording)."""
    import campaign_context
    known = campaign_context.requirement_map(campaign)
    try:
        relevance = float(proposal.get("campaign_score"))
    except (TypeError, ValueError):
        relevance = None
    notes = []
    if relevance is None or not 0 <= relevance <= 10:
        notes.append("The AI gave no valid campaign score; counted as 0.")
        relevance = 0.0

    def ids(field):
        out = []
        for value in proposal.get(field) or []:
            value = str(value).strip().upper()
            if value in known and value not in out:
                out.append(value)
            elif value not in known:
                notes.append(f"Ignored unknown requirement id '{value}'.")
        return out
    matched = ids("matched")
    unmet = [i for i in ids("unmet") if i not in matched]
    evidence = []
    for n in proposal.get("evidence") or []:
        try:
            n = int(n)
        except (TypeError, ValueError):
            continue
        if first <= n <= last and n not in [e["sentence"] for e in evidence]:
            evidence.append({"sentence": n, "start": round(sents[n]["start"], 2),
                             "end": round(sents[n]["end"], 2), "text": sents[n]["text"][:400]})
    if matched and not evidence:
        notes.append("No transcript sentence inside the clip was cited as evidence.")
    total = len(matched) + len(unmet)
    coverage = (len(matched) / total) if total else relevance / 10
    story_score = candidate["overall"]
    w = CAMPAIGN_WEIGHTS
    overall = round(w["story"] * story_score + w["relevance"] * relevance
                    + w["coverage"] * coverage * 10, 2)
    def describe(short):
        r = known[short]
        return {"id": r["id"], "ref": short, "category": r["category"],
                "type": r["type"], "instruction": r["instruction"][:300]}
    candidate.update(overall=overall, raw_score=candidate["raw_score"])
    candidate["campaign"] = {
        "campaign_id": campaign["id"], "requirements_source": campaign["source"],
        "relevance": round(relevance, 1), "coverage": round(coverage, 2),
        "story_score": story_score, "excluded": proposal.get("excluded") is True,
        "explanation": str(proposal.get("campaign_why") or "")[:400],
        "matched": [describe(i) for i in matched], "unmet": [describe(i) for i in unmet],
        "evidence": evidence[:6], "notes": notes}
    return candidate


def _overlap(a, b):
    inter = max(0.0, min(a["end"], b["end"]) - max(a["start"], b["start"]))
    shorter = min(a["end"] - a["start"], b["end"] - b["start"])
    return inter / max(1e-6, shorter)


def _jaccard(a, b):
    x = set(re.findall(r"\w+", a.lower()))
    y = set(re.findall(r"\w+", b.lower()))
    return len(x & y) / max(1, len(x | y))


def dedupe(candidates, overlap=0.3, text=0.6):
    """Best first; drop any candidate that overlaps or repeats a kept one.

    30 % of the shorter clip counts as a duplicate: lead-in context makes
    neighbouring stories grow into each other (real GTA run: 4:31-4:51 and
    4:44-5:00 overlapped by 47 % and were both kept at the old 50 %)."""
    kept, dropped = [], []
    for c in sorted(candidates, key=lambda c: -c["overall"]):
        twin = next((k for k in kept if _overlap(c, k) >= overlap
                     or _jaccard(c["story"]["text"], k["story"]["text"]) >= text), None)
        if twin:
            dropped.append({"start": c["start"], "end": c["end"], "duplicate_of": twin["start"]})
        else:
            kept.append(c)
    return kept, dropped


def choose(candidates, duration, max_clips=None, min_score=None):
    """Adaptive selection: floor, margin below the best, length-based cap."""
    if not candidates:
        return [], None
    best = candidates[0]["overall"]
    wanted = STORY_FLOOR if min_score is None else float(min_score)
    threshold = round(max(STORY_FLOOR, min(wanted, best - RELATIVE_MARGIN)), 2)
    cap = highlights.quality_cap(duration, max_clips)
    return [c for c in candidates if c["overall"] >= threshold][:cap], threshold


# -------------------------------------------------------------- entry point

def _load_timeline(path):
    """This project's cached audio timeline (audio_features.npz), or None."""
    try:
        import evidence
        return evidence.load_timeline(Path(path) / evidence.AUDIO_CACHE)
    except Exception:          # numpy missing or unreadable cache: transcript only
        return None


def coverage(sents, parts, duration):
    """How much of the source the judged parts cover."""
    seen = set()
    for a, b in parts:
        seen.update(range(a, b + 1))
    speech = sum(s["end"] - s["start"] for s in sents)
    span = (sents[-1]["end"] - sents[0]["start"]) if sents else 0.0
    return {"sentences_in_parts": len(seen), "sentences": len(sents),
            "transcript_start": round(sents[0]["start"], 2) if sents else None,
            "transcript_end": round(sents[-1]["end"], 2) if sents else None,
            "span_share": round(min(1.0, span / max(1e-6, duration)), 3),
            "speech_share": round(min(1.0, speech / max(1e-6, duration)), 3)}


def _brief(c, **extra):
    return {"start": c["start"], "end": c["end"], "duration": c["duration"],
            "hook": c["hook"], "overall": c["overall"], "quality": c.get("quality"),
            "breakdown": c.get("breakdown"), "reason": c.get("reason"), **extra}


def select(path, provider, title="", min_len=15, max_len=SHORTS_MAX,
           max_clips=None, min_score=None, progress=None, campaign=None, topic=None,
           should_stop=None):
    """Write segments.json / selection.json for clip mode "story".

    Returns the selection stats. Raises ValueError when there is no
    transcript to read. selection.json also holds the discovery funnel
    (``diagnostics``), every rejected proposal with its reason
    (``rejected``) and valid stories that were not selected (``review``).
    """
    path = Path(path)
    data = json.loads((path / "transcript.json").read_text(encoding="utf-8"))
    words = clean_words(data.get("words"))
    if not words:
        raise ValueError("Story mode needs a transcript with words.")
    sents = sentences(words)
    try:
        scene_list = json.loads((path / "scenes.json").read_text(encoding="utf-8"))["scenes"]
    except (OSError, ValueError, KeyError):
        scene_list = []
    timeline = _load_timeline(path)
    marks = audio_marks(sents, timeline)
    started = time.time()
    report = []
    proposals, warnings = judge_chunks(path, provider, sents, title, progress,
                                       campaign=campaign, marks=marks, topic=topic,
                                       report=report, min_len=min_len, max_len=max_len,
                                       should_stop=should_stop)
    duration = float(data.get("duration") or words[-1]["end"])
    built, rejected = [], []
    for p in proposals:
        c, why = build_checked(p, sents, words, scene_list, min_len, max_len, duration,
                               campaign, timeline)
        if c:
            built.append(c)
            continue
        lo = p.get("first") if isinstance(p.get("first"), int) else None
        hi = p.get("last") if isinstance(p.get("last"), int) else None
        inside = lo is not None and hi is not None and 0 <= lo <= hi < len(sents)
        rejected.append({"stage": "build", "reason": why, "part": p.get("part"),
                         "hook": str(p.get("title") or "")[:90],
                         "start": round(sents[lo]["start"], 2) if inside else None,
                         "end": round(sents[hi]["end"], 2) if inside else None})
    excluded = [c for c in built if (c.get("campaign") or {}).get("excluded")]
    built = [c for c in built if c not in excluded]
    for c in excluded:
        rejected.append(_brief(c, stage="campaign", reason="shows something the campaign "
                               "excludes: " + c["campaign"]["explanation"][:200]))
    valid = len(built) + len(excluded)
    ranked, duplicates = dedupe(built)
    for d in duplicates:
        rejected.append({"stage": "duplicate", "start": d["start"], "end": d["end"],
                         "reason": f"overlaps or repeats the stronger story at "
                                   f"{_clock(d['duplicate_of'])}"})
    chosen, threshold = choose(ranked, duration, max_clips, min_score)
    cap = highlights.quality_cap(duration, max_clips)
    review = []
    for c in ranked:
        if c in chosen:
            continue
        why = (f"score {c['overall']:.1f} is below the threshold {threshold:.2f}"
               if threshold is not None and c["overall"] < threshold else
               f"above the threshold but beyond the {cap} clips kept for a video this long")
        review.append(_brief(c, why=why, candidate=c))
    chosen.sort(key=lambda c: c["start"])
    for rank, c in enumerate(sorted(chosen, key=lambda c: -c["overall"]), 1):
        c["rank"] = rank
    statuses = [r.get("status") for r in report]
    judged = sum(s in ("stories", "empty") for s in statuses)
    if not report or not judged:
        status = "ai_failed"
    elif judged < len(report):
        status = "partial"
    elif not proposals:
        status = "empty"
    elif not ranked:
        status = "all_rejected"
    elif not chosen:
        status = "below_threshold"
    else:
        status = "ok"
    # Tiers use story quality; for campaigns the ranking also blends in
    # campaign fit, which must not make a weak story look "strong".
    strong = [c for c in chosen if c.get("quality", c["overall"]) >= STRONG_SCORE]
    diagnostics = {
        "status": status,
        "source_duration": round(duration, 2),
        "coverage": coverage(sents, chunks(sents), duration),
        "parts": len(report), "parts_judged": judged,
        "parts_with_stories": statuses.count("stories"),
        "parts_empty": statuses.count("empty"),
        "parts_failed": statuses.count("failed") + statuses.count("malformed"),
        "parts_from_cache": sum(1 for r in report if r.get("cached")),
        "raw_moments": len(proposals), "evaluated": len(proposals),
        "scored": valid, "distinct": len(ranked),
        "strong": len(strong), "good": len(chosen) - len(strong),
        "needs_review": len(review), "rejected": len(rejected),
        "rejection_reasons": _reason_counts(rejected),
        "threshold": threshold, "strong_score": STRONG_SCORE, "min_score": min_score,
        "threshold_rule": (f"max(floor {STORY_FLOOR:g}, min(your minimum "
                           f"{min_score if min_score is not None else STORY_FLOOR:g}, best "
                           f"story - {RELATIVE_MARGIN:g}))"),
        "clip_cap": cap,
        "duration_rule": {"min_len": min_len, "max_len": max_len,
                          "too_short": sum(1 for r in rejected
                                           if str(r.get("reason", "")).startswith("too short"))},
        "signals": {"transcript": True, "audio": has_audio(timeline),
                    "audio_marked_lines": len(marks[0]), "visual": False,
                    "scene_labels": "observation only (never changes a score)"
                    if scene_list else None},
        "topic": topic or None,
        "part_report": report,
    }
    stats = {
        "mode": "story", "version": VERSION, "judge": provider.label,
        "source_duration": round(duration, 2), "sentences": len(sents),
        "parts": len(chunks(sents)), "proposals": len(proposals), "valid": len(built),
        "candidates": len(ranked), "duplicates_removed": len(duplicates),
        "passing": len(chosen), "threshold": threshold, "floor": STORY_FLOOR,
        "min_score": threshold if threshold is not None else min_score,
        "diagnostics": diagnostics,
        "rejected": rejected[:200],
        "review": review[:REVIEW_KEEP],
        "score_min": min((c["overall"] for c in ranked), default=None),
        "score_max": max((c["overall"] for c in ranked), default=None),
        "passing_score_min": min((c["overall"] for c in chosen), default=None),
        "passing_score_max": max((c["overall"] for c in chosen), default=None),
        "duration_min": min((c["duration"] for c in chosen), default=None),
        "duration_max": max((c["duration"] for c in chosen), default=None),
        "max_duration": SHORTS_MAX, "warnings": warnings,
        "min_len": min_len, "max_len": max_len,
        "seconds": round(time.time() - started, 1),
        "ranked": [{k: c[k] for k in ("start", "end", "overall", "hook")} for c in ranked[:30]]}
    if campaign is not None:
        import campaign_context
        stats["campaign"] = {**campaign_context.summary(campaign),
                             "excluded": [{"start": c["start"], "end": c["end"],
                                           "hook": c["hook"],
                                           "why": c["campaign"]["explanation"]}
                                          for c in excluded],
                             "weights": CAMPAIGN_WEIGHTS}
    (path / "segments.json").write_text(json.dumps(chosen, indent=1, ensure_ascii=False),
                                        encoding="utf-8")
    (path / "selection.json").write_text(json.dumps(stats, indent=1, ensure_ascii=False),
                                         encoding="utf-8")
    applog.info("story.select", f"Story mode: {len(chosen)} of {len(ranked)} stories selected",
                proposals=len(proposals), threshold=threshold, warnings=len(warnings) or None)
    print(f"Story mode: {len(proposals)} stories proposed, {len(ranked)} distinct, "
          f"{len(chosen)} selected (threshold {threshold}).", flush=True)
    d = diagnostics
    print(f"Discovery: {d['parts_judged']}/{d['parts']} parts judged "
          f"({d['parts_from_cache']} from cache, {d['parts_empty']} with no moments, "
          f"{d['parts_failed']} failed); {d['raw_moments']} moments, {d['scored']} scored, "
          f"{d['strong']} strong, {d['good']} good, {d['needs_review']} for review, "
          f"{d['rejected']} rejected; status {d['status']}.", flush=True)
    for reason, count in d["rejection_reasons"].items():
        print(f"  rejected {count}x: {reason}", flush=True)
    return stats


def _reason_counts(rejected):
    """{general reason: count} - numbers stripped so similar reasons group."""
    counts = {}
    for r in rejected:
        reason = r.get("reason") or "unknown"
        if r.get("stage") == "duplicate":
            key = "duplicate of a stronger story"
        elif r.get("stage") == "campaign":
            key = "excluded by the campaign"
        else:
            key = re.sub(r"\(.*?\)|\d+(\.\d+)?(/10)?( s)?", "#", reason)
            key = re.sub(r"(#\W*)+", "# ", key).strip(" #")
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: -kv[1]))


def available(options):
    """The project's AI judge for story mode, or None."""
    if not options.get("llm"):
        return None
    import llm as llm_mod
    try:
        provider = llm_mod.get_provider(options.get("llm_provider") or "ollama", options["llm"])
    except ValueError:
        return None
    ok, _ = provider.available()
    return provider if ok else None
