"""Minimum-three candidate policy.

The AI judge is a quality evaluator, not an absolute gatekeeper: when fewer
than ``MINIMUM`` clips pass the normal selection, the best remaining
candidates are added as clearly marked lower-confidence suggestions instead
of returning nothing.

Levels (the normal selection is level 1 and is never changed here):

2. relaxed - candidates the normal selection already scored but left out
   (below the threshold, or beyond the clip cap), best first;
3. fallback discovery - the rule-scored candidate windows Chopify already
   found from the transcript, audio loudness and visual evidence
   (``candidates.json``); no AI model is called again. Without that file,
   sentence windows are scored from the transcript (no model either).

Every added clip keeps its real score (a 4.2 stays 4.2) and gets a
``fallback`` block saying which level it came from and why it is shown. A
candidate is only added when it is usable:

* inside the source and within the clip length limits;
* distinct: overlapping a kept clip by at most ``MAX_OVERLAP`` of the shorter
  clip and not repeating its words;
* not mostly silence (unless the audio shows clear action) and not mostly a
  break screen (menu, loading, BRB, static...).

Picks are spread over the video first (best candidate in each part of the
video), then the rule relaxes to the best remaining anywhere; ends on an
unfinished sentence are only accepted when nothing cleaner is left. When a
video cannot give three valid clips the selection says why instead of
inventing clips.
"""
import json
import math
import re
from pathlib import Path

VERSION = 1
MINIMUM = 3
MAX_OVERLAP = 0.3
MAX_TEXT_SIMILARITY = 0.6
MAX_DEAD_AIR = 0.6
LOUD_AUDIO = 5.0            # evidence.audio this high explains a quiet transcript
MAX_BREAK_SCREEN = 0.5
EXCLUDED_TOLERANCE = 0.5    # seconds a suggestion may touch a moment the campaign excludes
DANGLING = re.compile(r"\b(and|but|so|because|the|a|an|to|of|with|like|if|or)[\s.,]*$", re.I)
LABEL = "Lower confidence"
HEADLINE_NONE = ("No high-confidence moments found. Showing the {n} best available "
                 "clip{s} instead.")
HEADLINE_SOME = ("Only {passing} high-confidence moment{ps} found. Added {n} lower-"
                 "confidence suggestion{s} to reach {target}.")


def target(max_clips=None):
    """How many clips the policy guarantees (never more than the user's cap)."""
    if isinstance(max_clips, int) and not isinstance(max_clips, bool) and max_clips >= 1:
        return min(MINIMUM, max_clips)
    return MINIMUM


def _num(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _overlap(a, b):
    inter = max(0.0, min(a["end"], b["end"]) - max(a["start"], b["start"]))
    shorter = min(a["end"] - a["start"], b["end"] - b["start"])
    return inter / shorter if shorter > 0 else 1.0


def _words_of(text):
    return set(re.findall(r"\w+", str(text or "").lower()))


def _text(c, words):
    if c.get("text"):
        return c["text"]
    story = c.get("story") or {}
    if story.get("text"):
        return story["text"]
    return " ".join(str(w.get("word", "")) for w in words
                    if c["start"] <= float(w["start"]) < c["end"])


def _similar(a, b):
    x, y = _words_of(a), _words_of(b)
    if not x or not y:
        return False
    return len(x & y) / len(x | y) >= MAX_TEXT_SIMILARITY


def dead_air(words, start, end, gap=2.0):
    """Share of [start, end) without speech (pauses over ``gap`` seconds)."""
    inside = [w for w in words if start <= float(w["start"]) < end]
    if not inside:
        return 1.0
    silent = max(0.0, float(inside[0]["start"]) - start) + max(0.0, end - float(inside[-1]["end"]))
    for a, b in zip(inside, inside[1:]):
        pause = float(b["start"]) - float(a["end"])
        if pause > gap:
            silent += pause
    return min(1.0, silent / max(1e-6, end - start))


# Only explicit break screens: the scene classifier is in observation mode and
# labels talking heads "static" (seen on a real trading video), so "static",
# "intro" and "outro" never exclude a clip.
BREAK_LABELS = {"starting_soon", "menu", "loading", "brb"}


def break_share(scene_list, start, end):
    if not scene_list:
        return 0.0
    bad = 0.0
    for s in scene_list:
        if s.get("label") in BREAK_LABELS:
            bad += max(0.0, min(end, float(s["end"])) - max(start, float(s["start"])))
    return bad / max(1e-6, end - start)


def problem(c, words, scene_list, duration, min_len, max_len):
    """Why candidate ``c`` cannot be shown, or None when it is usable."""
    start, end = _num(c.get("start")), _num(c.get("end"))
    score = _num(c.get("overall"))
    if start is None or end is None or score is None or end <= start:
        return "invalid times or score"
    if start < 0 or (duration and end > duration + 0.05):
        return "outside the source video"
    length = end - start
    if min_len and length < float(min_len) - 0.5:
        return f"shorter than the {float(min_len):g} s minimum"
    if max_len and length > float(max_len) + 0.05:
        return f"longer than the {float(max_len):g} s limit"
    if not 0 <= score <= 10:
        return "score outside 0-10"
    if words:
        audio = _num((c.get("evidence") or {}).get("audio")) if isinstance(
            c.get("evidence"), dict) else None
        if dead_air(words, start, end) > MAX_DEAD_AIR and not (audio and audio >= LOUD_AUDIO):
            return "mostly silent"
    if break_share(scene_list, start, end) > MAX_BREAK_SCREEN:
        return "mostly a break screen (menu, loading, BRB...)"
    return None


def _distinct(c, kept, words):
    text = _text(c, words)
    for k in kept:
        if _overlap(c, k) > MAX_OVERLAP:
            return False
        if _similar(text, _text(k, words)):
            return False
    return True


def _dangling(c, words):
    text = _text(c, words).strip()
    return bool(text) and bool(DANGLING.search(text))


def top_up(chosen, pools, need, words=(), scene_list=(), duration=None,
           min_len=0, max_len=None, blocked=()):
    """Return (added, skipped) - at most ``need`` usable, distinct candidates.

    ``pools`` is a list of (level, why, candidates); candidates may be a
    function, called only when the earlier pools fell short. Each pool is
    tried in order, best score first. Pass 1 takes the best candidate in each
    part of the video not yet covered by a clip (spread), pass 2 the best
    remaining anywhere, pass 3 also accepts ends on an unfinished sentence.
    When that falls short (long windows in a short video block each other), a
    second attempt prefers windows that fit the video's share per clip and
    is kept if it finds more. ``blocked`` ranges (moments the campaign
    excludes) are never overlapped. Scores are never changed."""
    words = list(words or [])
    if need <= 0:
        return [], {}
    resolved = []

    def pool_at(index):
        while len(resolved) <= index:
            level, why, pool = pools[len(resolved)]
            resolved.append((level, why, list(pool() or []) if callable(pool) else pool))
        return resolved[index]

    best, best_skipped = _pick(chosen, pool_at, len(pools), need, words, scene_list,
                               duration, min_len, max_len, blocked=blocked)
    if len(best) < need:
        span = float(duration or 0)
        if span <= 0:
            for i in range(len(pools)):
                span = max([span] + [float(c.get("end") or 0) for c in pool_at(i)[2]])
        share = span / max(1, need + len(chosen)) if span else 0
        if share and share >= float(min_len or 0):
            again, skipped = _pick(chosen, pool_at, len(pools), need, words, scene_list,
                                   duration, min_len, max_len, prefer_within=share,
                                   blocked=blocked)
            if len(again) > len(best):
                best, best_skipped = again, skipped
    return best, best_skipped


def _pick(chosen, pool_at, count, need, words, scene_list, duration, min_len, max_len,
          prefer_within=None, blocked=()):
    kept = [{"start": float(c["start"]), "end": float(c["end"]),
             "text": _text(c, words)} for c in chosen]
    excluded = [(float(b["start"]), float(b["end"])) for b in blocked]
    refused = set()

    def forbidden(c):
        start, end = float(c["start"]), float(c["end"])
        return any(min(end, b) - max(start, a) > EXCLUDED_TOLERANCE for a, b in excluded)
    added, skipped = [], {}
    span = float(duration or 0) or max([float(k["end"]) for k in kept] or [0])
    zones = max(1, need + len(kept))

    def zone(c):
        if span <= 0:
            return 0
        middle = (float(c["start"]) + float(c["end"])) / 2
        return min(zones - 1, int(middle / span * zones))

    def fits(c):
        return prefer_within is None or float(c["end"]) - float(c["start"]) <= prefer_within

    usable_by_pool = {}

    def usable(index):
        if index not in usable_by_pool:
            found = []
            for c in pool_at(index)[2]:
                reason = problem(c, words, scene_list, duration, min_len, max_len)
                if reason:
                    skipped[reason] = skipped.get(reason, 0) + 1
                    continue
                found.append(c)
            # compact attempt: windows over the share go shortest first
            found.sort(key=lambda c: (not fits(c),
                                      0.0 if fits(c) else float(c["end"]) - float(c["start"]),
                                      -float(c["overall"]), float(c["start"])))
            usable_by_pool[index] = found
        return usable_by_pool[index]

    # First attempt: each level fully (passes 1-3) before the next level.
    # Compact attempt: the strict passes over every level before relaxing,
    # so a long window is not taken while a fitting one is still untried.
    if prefer_within is None:
        order = [(index, p) for index in range(count) for p in (1, 2, 3)]
    else:
        order = [(index, p) for p in (1, 2, 3) for index in range(count)]
    for index, pass_number in order:
        if len(added) >= need:
            break
        level, why, _ = pool_at(index)
        for c in usable(index):
            if len(added) >= need:
                break
            if any(c is a["_source"] for a in added):
                continue
            if pass_number < 3 and (_dangling(c, words) or not fits(c)):
                continue
            if pass_number == 1 and zone(c) in {zone(k) for k in kept}:
                continue
            if not _distinct(c, kept, words):
                continue
            if forbidden(c):
                if id(c) not in refused:
                    refused.add(id(c))
                    skipped["excluded by the campaign"] = (
                        skipped.get("excluded by the campaign", 0) + 1)
                continue
            kept.append({"start": float(c["start"]), "end": float(c["end"]),
                         "text": _text(c, words)})
            added.append({"_source": c, "level": level, "why": why})
    return added, skipped


def mark(c, level, why, score_source):
    """The candidate as a lower-confidence suggestion; its score unchanged."""
    record = {k: v for k, v in c.items() if k not in ("text", "rank")}
    record["confidence"] = "low"
    record["fallback"] = {"level": level, "label": LABEL, "why": why,
                          "score_source": score_source}
    return record


def summary(passing, added, need, duration, min_len, skipped, levels, considered=None):
    """The selection's ``fallback`` block (and the message shown to the user)."""
    shown = passing + len(added)
    info = {"minimum": need, "passing": passing, "added": len(added),
            "levels": levels, "skipped": skipped}
    if added and not passing:
        n = len(added)
        info["message"] = HEADLINE_NONE.format(n=n, s="" if n == 1 else "s")
    elif added:
        n = len(added)
        info["message"] = HEADLINE_SOME.format(
            passing=passing, ps="" if passing == 1 else "s", n=n,
            s="" if n == 1 else "s", target=need)
    if shown < need:
        info["limitation"] = limitation(shown, need, duration, min_len, considered)
    return info


def limitation(shown, need, duration, min_len, considered=None):
    duration = float(duration or 0)
    min_len = float(min_len or 0)
    if min_len and duration and duration < need * min_len:
        return (f"This video lasts {duration:.0f} s: too short for {need} separate clips of "
                f"at least {min_len:g} s. {shown} clip{'' if shown == 1 else 's'} "
                "could be made; lower the minimum clip length for more.")
    if considered == 0 and not shown:
        return ("Chopify found no usable moments in this video: little or no speech and "
                "no clear audio or visual events. No clips were invented.")
    return (f"Only {shown} usable, distinct moment{'' if shown == 1 else 's'} found: the "
            "rest of the video is silent, a break screen, too short for the clip length "
            "or repeats a clip already shown. No clips were invented.")


def window_pool(words, min_len, max_len):
    """Extra level 3 windows: sentence windows close to the minimum length,
    scored by the same transcript rules (no AI). Used when the discovered
    candidates are all long, e.g. in a short video."""
    import score_clips
    if not words:
        return []
    sentences = score_clips.sentenceize(words)
    if not sentences:
        return []
    low = float(min_len or 15)
    high = float(max_len or 120)
    preferred = min(high, max(low, low * 1.25))
    found, _ = score_clips.discover_candidates(sentences, low, high, preferred_len=preferred,
                                               band=(low, max(low, preferred)))
    return found


def rule_pool(path, min_len, max_len, words):
    """Level 3 pool: candidates.json (already scored, no AI), or sentence
    windows scored from the transcript when it is missing."""
    import score_clips
    path = Path(path)
    try:
        candidates, _ = score_clips.load_candidates(path)
        return [c for c in candidates if isinstance(c, dict)]
    except SystemExit:
        pass
    if not words:
        return []
    sentences = score_clips.sentenceize(words)
    if not sentences:
        return []
    found, _ = score_clips.discover_candidates(sentences, min_len or 15, max_len or 120)
    return found


def _read(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def ensure_story(path, max_clips=None, min_len=0, max_len=None):
    """Apply the policy to a project's segments.json/selection.json: a fresh
    story-mode selection, or any cached selection made before this policy.

    Level 2 is the valid stories the judge scored below the threshold (in
    ``selection.review``, story mode only); level 3 the rule-scored
    candidates. Nothing is selected again and no AI model is called. Returns
    the ``fallback`` block written, or None when nothing was needed."""
    path = Path(path)
    segments = _read(path / "segments.json")
    selection = _read(path / "selection.json")
    if not isinstance(segments, list) or not isinstance(selection, dict):
        return None
    if selection.get("fallback") or selection.get("minimum_policy"):
        return selection.get("fallback")      # applied before: user edits are final
    need_total = target(max_clips)
    passing = sum(1 for s in segments if not s.get("fallback"))
    if len(segments) >= need_total:
        selection["minimum_policy"] = VERSION
        _write(path / "selection.json", selection)
        return None
    transcript = _read(path / "transcript.json") or {}
    words = [w for w in (transcript.get("words") or [])
             if isinstance(w, dict) and _num(w.get("start")) is not None
             and _num(w.get("end")) is not None]
    duration = _num(transcript.get("duration")) or _num(selection.get("source_duration"))
    scene_data = _read(path / "scenes.json") or {}
    scene_list = scene_data.get("scenes") if isinstance(scene_data, dict) else []
    review = [r["candidate"] for r in (selection.get("review") or [])
              if isinstance(r, dict) and isinstance(r.get("candidate"), dict)
              and (r["candidate"].get("visual") or {}).get("status") != "not_seen"]
    pools = [
        ("relaxed", "scored by the AI story judge below the normal threshold", review),
        ("rule_based", "found from the transcript, audio and visual signals without "
                       "the AI judge's approval",
         rule_pool(path, min_len, max_len, words)),
        ("rule_based", "found from the transcript (a shorter window) without the AI "
                       "judge's approval",
         lambda: window_pool(words, min_len, max_len)),
    ]
    blocked = [e for e in ((selection.get("campaign") or {}).get("excluded") or [])
               if isinstance(e, dict) and _num(e.get("start")) is not None
               and _num(e.get("end")) is not None]
    added, skipped = top_up(segments, pools, need_total - len(segments), words,
                            scene_list or [], duration, min_len, max_len, blocked=blocked)
    sources = {"relaxed": "AI story judge", "rule_based":
               "automatic rule score (transcript, audio, visual)"}
    new = [mark(a["_source"], a["level"], a["why"], sources[a["level"]]) for a in added]
    review_keys = {(round(float(c["start"]), 2), round(float(c["end"]), 2)) for c in new}
    selection["review"] = [r for r in (selection.get("review") or [])
                           if (round(float(r.get("start") or -1), 2),
                               round(float(r.get("end") or -1), 2)) not in review_keys]
    levels = {}
    for a in added:
        levels[a["level"]] = levels.get(a["level"], 0) + 1
    info = summary(passing, new, need_total, duration, min_len, skipped, levels,
                   considered=len(review) + len(pools[1][2]) + len(segments))
    # The existing clips are kept exactly as they are (fields, rank, order);
    # suggestions rank after them and slot in by start time.
    last = max([int(_num(c.get("rank")) or 0) for c in segments] + [len(segments)])
    for rank, c in enumerate(sorted(new, key=lambda c: -float(c["overall"])), last + 1):
        c["rank"] = rank
    in_order = all(float(a["start"]) <= float(b["start"])
                   for a, b in zip(segments, segments[1:]))
    combined = (sorted(segments + new, key=lambda c: float(c["start"])) if in_order
                else segments + new)
    selection["fallback"] = info
    selection["minimum_policy"] = VERSION
    diagnostics = selection.get("diagnostics")
    if isinstance(diagnostics, dict):
        diagnostics["fallback"] = len(new)
        if diagnostics.get("needs_review") is not None:
            diagnostics["needs_review"] = len(selection["review"])
    _write(path / "segments.json", combined)
    _write(path / "selection.json", selection)
    _report(info)
    return info


def _write(target_path, data):
    from projects import _retry_sharing   # Studio may be reading the file
    temp = target_path.with_suffix(target_path.suffix + ".tmp")
    temp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    _retry_sharing(lambda: temp.replace(target_path))


def _report(info):
    if info.get("message"):
        print(info["message"], flush=True)
    if info.get("limitation"):
        print(info["limitation"], flush=True)
    try:
        import applog
        applog.info("selection.minimum", info.get("message") or info.get("limitation")
                    or "minimum clips checked", added=info["added"], passing=info["passing"])
    except Exception:
        pass
