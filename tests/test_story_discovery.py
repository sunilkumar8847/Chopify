"""High-recall story discovery: funnel diagnostics, rejection reasons, complete
boundaries, audio cues, topic guidance, cache keys and the 0.75% engagement fix.

The AI judge is always a fake; projects use real local media (FFmpeg)."""
import json

import numpy as np
import pytest

import campaign_compliance
import campaign_context
import campaign_requirements as cr
import llm
import projects
import score_clips
import story
from test_campaign_discovery import _video, approved_campaign, fit
from test_story import FakeJudge, proposal, talk


class Timeline:
    """Per-second audio: quiet (-30 dB) except the ``loud`` (start, end) seconds."""
    def __init__(self, seconds, loud=()):
        self.rms = np.full(int(seconds), -30.0)
        for a, b in loud:
            self.rms[a:b] = -8.0

    def _baseline(self):
        return np.full(len(self.rms), -30.0)


def write(folder, seconds=900):
    folder.mkdir(exist_ok=True)
    (folder / "transcript.json").write_text(json.dumps({"words": talk(seconds),
                                                        "duration": float(seconds)}),
                                            encoding="utf-8")
    return folder


def selection(folder):
    return json.loads((folder / "selection.json").read_text(encoding="utf-8"))


SENTS = story.sentences(talk(900))
WORDS = story.clean_words(talk(900))


# ------------------------------------------------------------ funnel stages

def test_empty_discovery_is_reported_as_empty_not_a_score_problem(tmp_path):
    folder = write(tmp_path / "p")
    stats = story.select(folder, FakeJudge(lambda first: []), min_score=8.0)
    d = stats["diagnostics"]
    assert d["status"] == "empty" and stats["passing"] == 0
    assert d["parts"] == d["parts_judged"] == d["parts_empty"] == len(story.chunks(SENTS))
    assert d["raw_moments"] == d["scored"] == d["rejected"] == 0
    assert json.loads((folder / "segments.json").read_text(encoding="utf-8")) == []


def test_ai_failure_is_distinguished_from_an_empty_result(tmp_path, monkeypatch):
    monkeypatch.setattr(story.time, "sleep", lambda s: None)

    class Down(FakeJudge):
        def chat_json(self, system, user, schema=None):
            raise llm.LLMError("connection reset")
    folder = write(tmp_path / "p", 300)
    report = []
    proposals, warnings = story.judge_chunks(folder, Down(lambda f: []),
                                             story.sentences(talk(300)), "x",
                                             sleep=lambda s: None, report=report)
    assert proposals == [] and warnings and all(r["status"] == "failed" for r in report)
    stats = story.select(folder, Down(lambda f: []))
    assert stats["diagnostics"]["status"] == "ai_failed"
    assert stats["diagnostics"]["parts_failed"] == stats["diagnostics"]["parts"]


def test_partial_failure_keeps_the_other_parts(tmp_path, monkeypatch):
    monkeypatch.setattr(story.time, "sleep", lambda s: None)

    class Flaky(FakeJudge):
        def chat_json(self, system, user, schema=None):
            if "Transcript sentences 0-" in user:
                raise llm.LLMError("rate limit")
            return super().chat_json(system, user, schema)
    folder = write(tmp_path / "p")
    stats = story.select(folder, Flaky(lambda first: [proposal(first + 2, first + 9, 8)]))
    d = stats["diagnostics"]
    assert d["status"] == "partial" and d["parts_failed"] == 1
    assert stats["passing"] >= 1


def test_malformed_ai_output_is_counted_and_never_crashes(tmp_path):
    class Odd(FakeJudge):
        def chat_json(self, system, user, schema=None):
            first = int(user.split("Transcript sentences ")[1].split("-")[0])
            self.calls.append(user)
            if first == 0:
                return ["not", "an", "object"]
            if len(self.calls) == 2:
                return {"summary": "s", "stories": "a string, not a list"}
            return {"summary": "s", "stories": [
                "bare text", proposal(first + 2, first + 9, 8),
                {**proposal(first + 2, first + 9), "hook_score": 42},
                {**proposal(first + 2, first + 9), "first": "x"}]}
    folder = write(tmp_path / "p")
    stats = story.select(folder, Odd(lambda f: []))
    d = stats["diagnostics"]
    statuses = [r["status"] for r in d["part_report"]]
    assert statuses[0] == "malformed" and "empty" in statuses
    assert any("not usable" in w for w in stats["warnings"])
    assert any("not a list" in w for w in stats["warnings"])
    reasons = " ".join(r["reason"] for r in stats["rejected"])
    assert "hook score 42 is not 0-10" in reasons and "no valid sentence numbers" in reasons
    assert stats["passing"] >= 1


def test_every_rejection_has_a_reason_and_is_counted(tmp_path):
    folder = write(tmp_path / "p")

    def stories(first):
        if first:
            return []
        return [proposal(10, 18, 9, title="Keep"),
                proposal(11, 19, 7, title="Twin"),                      # duplicate
                {**proposal(30, 36), "coherence_score": 2, "title": "Half"},   # incomplete
                proposal(500, 510, title="Elsewhere")]                  # outside the part
    stats = story.select(folder, FakeJudge(stories))
    d = stats["diagnostics"]
    by = {r.get("hook") or r["stage"]: r for r in stats["rejected"]}
    assert "incomplete story" in by["Half"]["reason"]
    assert "outside the part" in by["Elsewhere"]["reason"]
    assert by["duplicate"]["stage"] == "duplicate"
    assert d["rejected"] == 3 == sum(d["rejection_reasons"].values())
    assert d["raw_moments"] == d["evaluated"] == 4 and d["scored"] == 2 and d["distinct"] == 1
    assert by["Half"]["start"] == pytest.approx(SENTS[30]["start"], abs=0.01)


def test_threshold_tiers_and_review_list(tmp_path):
    folder = write(tmp_path / "p")

    def stories(first):
        if first:
            return []
        return [proposal(5, 12, 9, title="Best"), proposal(40, 47, 7, title="Good"),
                proposal(60, 67, 4, title="Weak")]
    stats = story.select(folder, FakeJudge(stories), min_score=8.0)
    d = stats["diagnostics"]
    # threshold = max(5, min(8, best - 2.5)); the same value the UI shows
    assert stats["threshold"] == stats["min_score"] == pytest.approx(6.5)
    assert [s["hook"] for s in json.loads((folder / "segments.json").read_text(
        encoding="utf-8"))] == ["Best", "Good"]
    assert d["strong"] == 1 and d["good"] == 1 and d["needs_review"] == 1
    weak = stats["review"][0]
    assert weak["hook"] == "Weak" and "below the threshold" in weak["why"]
    assert weak["candidate"]["start"] == weak["start"]          # can be added back as is
    assert "best story - 2.5" in d["threshold_rule"]
    # the length-based cap: beyond it, stories go to review with that reason
    capped = story.select(folder, FakeJudge(stories), min_score=8.0, max_clips=1)
    assert capped["passing"] == 1
    assert any("beyond the 1 clips" in r["why"] for r in capped["review"])


def test_full_transcript_is_covered_and_reported(tmp_path):
    folder = write(tmp_path / "p")
    stats = story.select(folder, FakeJudge(lambda f: []))
    cov = stats["diagnostics"]["coverage"]
    assert cov["sentences_in_parts"] == cov["sentences"] == len(SENTS)
    assert cov["span_share"] > 0.99
    report = stats["diagnostics"]["part_report"]
    assert report[0]["start"] == pytest.approx(0, abs=0.1)
    assert report[-1]["end"] == pytest.approx(SENTS[-1]["end"], abs=0.01)


def test_a_story_across_a_chunk_border_is_found_once(tmp_path):
    folder = write(tmp_path / "p")
    parts = story.chunks(SENTS)
    (a0, a1), (b0, _) = parts[0], parts[1]
    border = [b0 + 1, a1 - 1]
    assert border[0] < border[1], "the overlap holds whole stories"
    stats = story.select(folder, FakeJudge(
        lambda first: [proposal(*border, 8, title="Across")] if first in (a0, b0) else []))
    assert stats["proposals"] == 2 and stats["passing"] == 1
    assert stats["diagnostics"]["rejection_reasons"] == {"duplicate of a stronger story": 1}


# ------------------------------------------------------- complete boundaries

def test_short_story_grows_with_its_own_build_up_first():
    """Long-form rule (prompt v7): a story shorter than the minimum grows only
    inside the related range the judge gave - build-up first."""
    c, why = story.build_checked({**proposal(20, 21), "chunk": [0, 60]}, SENTS, WORDS, [])
    assert why is None
    assert c["story"]["sentences"][0] < 20, "context before the event"
    assert c["duration"] >= 15
    assert any("same story's build-up" in n for n in c["boundaries"]["notes"])
    assert c["boundaries"]["original"] == [round(SENTS[20]["start"], 2),
                                           round(SENTS[21]["end"], 2)]


def test_event_already_under_way_gets_its_build_up():
    start = int(SENTS[20]["start"])
    tl = Timeline(900, loud=[(start, start + 2)])
    c, _ = story.build_checked({**proposal(20, 26), "chunk": [0, 60]}, SENTS, WORDS, [],
                               timeline=tl)
    assert c["story"]["sentences"][0] == 18 and c["start"] < SENTS[20]["start"]
    plain, _ = story.build_checked({**proposal(20, 26), "chunk": [0, 60]}, SENTS, WORDS, [])
    assert plain["story"]["sentences"][0] == 20, "without the audio cue nothing is added"


def test_loud_action_after_the_end_is_kept():
    end = SENTS[26]["end"]
    tl = Timeline(900, loud=[(int(end) + 1, int(end) + 3)])
    c, _ = story.build_checked({**proposal(20, 26), "chunk": [0, 60]}, SENTS, WORDS, [],
                               timeline=tl)
    assert c["story"]["sentences"][1] == 27
    assert any("still going" in n for n in c["boundaries"]["notes"])


def test_too_long_keeps_the_payoff_and_lowers_completeness():
    c, _ = story.build_checked({**proposal(0, 60), "chunk": [0, 60]}, SENTS, WORDS, [])
    assert c["duration"] <= 120 and c["story"]["sentences"][1] == 60
    assert c["breakdown"]["completeness"] == pytest.approx(7.0)     # 8 minus 1 for the cut
    assert any("lead-in/aftermath removed" in n for n in c["boundaries"]["notes"])


def test_incomplete_or_too_short_stories_are_rejected_with_reasons():
    c, why = story.build_checked({**proposal(5, 9), "payoff_score": 1, "chunk": [0, 60]},
                                 SENTS, WORDS, [])
    assert c is None and "payoff 1/10" in why
    short = story.sentences(talk(30))
    c, why = story.build_checked({**proposal(0, 2), "chunk": [0, 6]}, short,
                                 story.clean_words(talk(30)), [], min_len=60)
    assert c is None and why.startswith("too short")


def test_score_breakdown_is_explainable_and_not_inflated():
    p = {**proposal(5, 12), "hook_score": 9, "context_score": 6, "middle_score": 7,
         "payoff_score": 8, "coherence_score": 8, "engagement_score": 5, "chunk": [0, 60]}
    c, _ = story.build_checked(p, SENTS, WORDS, [])
    b = c["breakdown"]
    assert (b["hook"], b["context"], b["event"], b["payoff"], b["engagement"]) == (9, 6, 7, 8, 5)
    expected = round(0.22 * 9 + 0.12 * 6 + 0.14 * 7 + 0.24 * 8 + 0.16 * 8 + 0.12 * 5, 2)
    assert b["overall"] == c["overall"] == c["quality"] == pytest.approx(expected)
    assert b["completeness"] == pytest.approx(0.5 * 8 + 0.25 * 6 + 0.25 * 8)
    assert "campaign_relevance" not in b


# ------------------------------------------------------------ audio cues

def test_loud_lines_and_silent_stretches_are_marked_in_the_prompt():
    words = talk(300, gap_every=60)                 # 8 s without speech every 60 words
    sents = story.sentences(words)
    loud_at = int(sents[10]["start"])
    marks = story.audio_marks(sents, Timeline(400, loud=[(loud_at, loud_at + 2)]))
    assert marks[0].get(10) in ("!", "!!") and 0 not in marks[0]
    assert marks[1] and all("no speech for 8 s" in n for n in marks[1].values())
    prompt = story.chunk_prompt(sents, 0, 40, "GTA", [], marks=marks)
    assert f"[10] ({story._clock(sents[10]['start'])}) !" in prompt
    assert "(no speech for 8 s)" in prompt
    none = story.audio_marks(sents, None)
    assert none[0] == {} and none[1], "without audio only speech gaps are noted"


def test_select_records_which_signals_were_used(tmp_path):
    folder = write(tmp_path / "p")
    d = story.select(folder, FakeJudge(lambda f: []))["diagnostics"]
    assert d["signals"]["transcript"] is True and d["signals"]["visual"] is False
    assert d["signals"]["audio"] is False                 # no audio_features.npz here


def test_prompt_asks_for_high_recall_not_none_rather_than_weak():
    assert "return none rather than weak ones" not in story.SYSTEM
    assert "List 2 to 5 stories" in story.SYSTEM and "gameplay" in story.SYSTEM
    assert "NEVER leave a situation out" in story.SYSTEM, "the judge never filters on length or polish"
    assert "rated SEPARATELY" in story.CAMPAIGN_SYSTEM


# ----------------------------------------------------------- cache keys

def test_prompt_version_and_topic_change_the_cache(tmp_path, monkeypatch):
    folder = write(tmp_path / "p", 300)
    judge = FakeJudge(lambda f: [])
    story.select(folder, judge)
    n = len(judge.calls)
    story.select(folder, judge)
    assert len(judge.calls) == n, "cached"
    story.select(folder, judge, topic="sharks")
    assert len(judge.calls) == 2 * n, "a topic is part of the prompt and the key"
    assert "especially interested in: sharks" in judge.calls[-1]
    monkeypatch.setattr(story, "PROMPT_VERSION", story.PROMPT_VERSION + 1)
    story.select(folder, judge)
    assert len(judge.calls) == 3 * n, "a new prompt version judges again"


def test_selection_key_changes_with_the_story_prompt_version(monkeypatch):
    options = projects.validate_options({"clip_mode": "story", "llm": "fake"})
    before = projects.score_keys("k", {"words": []}, options)[1]
    monkeypatch.setattr(story, "PROMPT_VERSION", story.PROMPT_VERSION + 1)
    assert projects.score_keys("k", {"words": []}, options)[1] != before


# ------------------------------------------------------- project pipeline

def story_project(tmp_path, monkeypatch, stories, options):
    video = _video(tmp_path / "game.mp4", 60)
    words = talk(60)

    def whisper(video_path, workdir, *a, **k):
        projects.atomic_json(workdir / "transcript.json", {
            "video": str(video_path), "duration": 60.0, "words": words, "segments": []})
    monkeypatch.setattr(projects.dt, "transcribe", whisper)
    judge = FakeJudge(stories)
    monkeypatch.setattr(story, "available", lambda o: judge)
    # 60 s test videos: a minimum the stories can meet (new projects default to 75 s)
    state = projects.create_project(tmp_path / "projects", str(video),
                                    {"min_len": 15, **options})
    return projects.project_path(tmp_path / "projects", state["id"]), judge


def test_story_mode_topic_guides_instead_of_filtering(tmp_path, monkeypatch):
    path, judge = story_project(tmp_path, monkeypatch,
                                lambda first: [proposal(1, 5, 8, title="Unrelated chase")],
                                {"clip_mode": "story", "search": "handling rejection"})

    def strict(*a, **k):
        raise AssertionError("strict keyword search must not replace story discovery")
    monkeypatch.setattr(score_clips, "run", strict)
    state = projects.run_project(path, action="prepare")
    assert state["status"] == "review"
    assert "especially interested in: handling rejection" in judge.calls[0]
    segments = json.loads((path / "segments.json").read_text(encoding="utf-8"))
    judged = [s for s in segments if not s.get("fallback")]
    assert [s["hook"] for s in judged] == ["Unrelated chase"], "not excluded by the topic"
    # the minimum-three policy adds marked suggestions; never in place of it
    assert all(s["confidence"] == "low" for s in segments if s.get("fallback"))
    assert selection(path)["diagnostics"]["topic"] == "handling rejection"


def test_automatic_mode_keeps_strict_search(tmp_path, monkeypatch):
    path, judge = story_project(tmp_path, monkeypatch, lambda f: [],
                                {"clip_mode": "auto", "search": "boss"})
    calls = []

    def strict(folder, **k):
        calls.append(k)
        (folder / "segments.json").write_text("[]", encoding="utf-8")
        (folder / "selection.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(score_clips, "run", strict)
    projects.run_project(path, action="prepare")
    assert calls and judge.calls == []


def test_empty_story_discovery_shows_the_best_available_clips(tmp_path, monkeypatch):
    path, _ = story_project(tmp_path, monkeypatch, lambda f: [], {"clip_mode": "story"})
    projects.run_project(path, action="prepare")
    picked = selection(path)
    assert picked["diagnostics"]["status"] == "empty", "the judge's verdict stays honest"
    assert picked["fallback"]["message"].startswith("No high-confidence moments found")
    segments = json.loads((path / "segments.json").read_text(encoding="utf-8"))
    assert len(segments) == 3 and all(s["fallback"] for s in segments)


def test_empty_story_discovery_explains_itself_on_render(tmp_path, monkeypatch):
    import minimum_clips
    # nothing usable for the minimum-three policy either (e.g. silent footage)
    monkeypatch.setattr(minimum_clips, "rule_pool", lambda *a, **k: [])
    monkeypatch.setattr(minimum_clips, "window_pool", lambda *a, **k: [])
    path, _ = story_project(tmp_path, monkeypatch, lambda f: [], {"clip_mode": "story"})
    projects.run_project(path, action="prepare")
    assert selection(path)["diagnostics"]["status"] == "empty"
    with pytest.raises(ValueError, match="found no moments") as err:
        projects.run_project(path, action="all")
    assert "quality floor" not in str(err.value), "not blamed on the score"
    assert projects.read_project(path)["status"] == "failed"


# ------------------------------------------------------ campaign compatibility

def test_campaign_relevance_stays_separate_from_story_quality(tmp_path):
    ctx = approved_campaign()
    folder = write(tmp_path / "p")
    stats = story.select(folder, FakeJudge(lambda first: [
        fit(first + 2, first + 7, score=8, campaign_score=2, title="Off-brief but great")]
        if first == 0 else []), campaign=ctx)
    seg = json.loads((folder / "segments.json").read_text(encoding="utf-8"))[0]
    assert seg["quality"] == seg["campaign"]["story_score"] == seg["breakdown"]["overall"]
    assert seg["breakdown"]["campaign_relevance"] == 2
    assert seg["breakdown"]["ranking"] == seg["overall"] != seg["quality"]
    assert stats["diagnostics"]["status"] == "ok"


def test_percentage_filed_as_duration_never_limits_clip_length():
    engagement = {"category": "discovery.min_duration", "value": 0.75, "type": "hard",
                  "instruction": "ALL CLIPS MUST REACH MINIMUM 0.75% Engagement to be Approved",
                  "quote": "", "applies_to": []}
    seconds = {**engagement, "value": 20, "instruction": "Clips must be at least 20 seconds"}
    assert cr.not_a_duration(engagement) and not cr.not_a_duration(seconds)
    assert not cr.not_a_duration({**engagement, "category": "editing.style"})
    assert campaign_context.duration_limits({"requirements": [engagement]}) == (None, None)
    assert campaign_context.duration_limits({"requirements": [engagement, seconds]}) == \
        (20.0, None)


def test_analysis_flags_a_percentage_duration_for_review():
    source = {"id": "brief", "name": "Campaign brief",
              "text": "ALL CLIPS MUST REACH MINIMUM 0.75% Engagement to be Approved"}
    item = cr.clean_item({"category": "discovery.min_duration", "value": 0.75,
                          "instruction": source["text"], "quote": source["text"],
                          "type": "hard", "verification": "manual", "status": "confirmed",
                          "confidence": 0.9, "applies_to": []}, source)
    assert item["status"] == "requires_clarification"
    assert any("not a clip length" in n for n in item["notes"])


def test_compliance_does_not_measure_a_percentage_as_seconds():
    import inspect
    assert "not_a_duration" in inspect.getsource(campaign_compliance)


def test_a_verdict_from_an_empty_part_does_not_poison_later_parts(tmp_path):
    """Real GTA run: empty parts' summaries ("largely repetitive commentary, no
    clear event") were fed forward and the judge then rejected every later
    part (the same part gave 0 moments with them and 5 without)."""
    class Verdicts(FakeJudge):
        def chat_json(self, system, user, schema=None):
            self.calls.append(user)
            first = int(user.split("Transcript sentences ")[1].split("-")[0])
            if first == 0:
                return {"summary": "The duo steals a plane and lands it on a beach.",
                        "stories": [proposal(2, 9, 8)]}
            return {"summary": "The transcript is largely repetitive commentary with no "
                               "clear, self-contained event.", "stories": []}
    folder = write(tmp_path / "p")
    judge = Verdicts(lambda f: [])
    story.select(folder, judge)
    later = judge.calls[-1]
    assert "steals a plane" in later, "events from parts with stories are kept as context"
    assert "repetitive commentary" not in later
    assert "never a verdict about the transcript" in story.SYSTEM


def test_strong_tier_uses_story_quality_not_campaign_blended_rank(tmp_path):
    ctx = approved_campaign()
    folder = write(tmp_path / "p")
    stats = story.select(folder, FakeJudge(lambda first: [
        fit(first + 2, first + 7, score=6, campaign_score=10, title="Weak but on-brief")]
        if first == 0 else []), campaign=ctx)
    seg = json.loads((folder / "segments.json").read_text(encoding="utf-8"))[0]
    assert seg["overall"] >= story.STRONG_SCORE > seg["quality"]
    assert stats["diagnostics"]["strong"] == 0 and stats["diagnostics"]["good"] == 1


def test_stories_widened_by_lead_in_that_overlap_by_a_third_are_duplicates():
    a = {"start": 271.7, "end": 291.9, "overall": 8.5, "story": {"text": "prison cell"}}
    b = {"start": 284.4, "end": 300.3, "overall": 8.3, "story": {"text": "pause menu"}}
    c = {"start": 300.5, "end": 320.0, "overall": 8.0, "story": {"text": "drive"}}
    kept, dropped = story.dedupe([a, b, c])
    assert kept == [a, c] and dropped[0]["start"] == 284.4


def test_a_partial_selection_is_finished_on_the_next_find_clips(tmp_path, monkeypatch):
    """Real GTA run: 10 of 18 parts hit the free-plan rate limit; the
    selection was cached as final, so Find clips again never judged them."""
    monkeypatch.setattr(story.time, "sleep", lambda s: None)
    down = {"on": True}

    class RateLimited(FakeJudge):
        def chat_json(self, system, user, schema=None):
            if down["on"]:
                raise llm.LLMError("Groq free-plan rate limit: wait about 745s more.")
            return super().chat_json(system, user, schema)
    judge = RateLimited(lambda first: [proposal(1, 5, 8, title="Chase")])
    path, _ = story_project(tmp_path, monkeypatch, lambda f: [], {"clip_mode": "story"})
    monkeypatch.setattr(story, "available", lambda o: judge)
    projects.run_project(path, action="prepare")
    assert selection(path)["diagnostics"]["status"] == "ai_failed"
    assert "selection" not in projects.read_project(path)["cache"]
    down["on"] = False
    projects.run_project(path, action="prepare")
    assert selection(path)["diagnostics"]["status"] == "ok"
    assert [s["hook"] for s in json.loads((path / "segments.json").read_text(
        encoding="utf-8")) if not s.get("fallback")] == ["Chase"]
    calls = len(judge.calls)
    projects.run_project(path, action="prepare")
    assert len(judge.calls) == calls, "a complete selection is cached as before"
