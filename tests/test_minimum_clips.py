"""Minimum-three candidate policy (minimum_clips.py).

When the AI judge accepts fewer than three clips (or none, or fails), the best
remaining distinct candidates are added as lower-confidence suggestions with
their real scores; a video that cannot give three valid clips says why."""
import json

import pytest

import campaign_render
import campaign_requirements as cr
import llm
import minimum_clips
import projects
import score_clips
import story
from test_campaign_discovery import _video
from test_story import FakeJudge, proposal, talk

MIN_LEN, MAX_LEN = 15, 60


def write(folder, seconds=900, words=None):
    folder.mkdir(exist_ok=True)
    (folder / "transcript.json").write_text(json.dumps({
        "words": talk(seconds) if words is None else words,
        "duration": float(seconds)}), encoding="utf-8")
    return folder


def read(folder, name):
    return json.loads((folder / name).read_text(encoding="utf-8"))


def run_story(folder, judge, max_clips=None):
    """story.select, then the policy exactly as projects.run_project applies it."""
    story.select(folder, judge, min_len=MIN_LEN, max_len=MAX_LEN, max_clips=max_clips)
    info = minimum_clips.ensure_story(folder, max_clips=max_clips, min_len=MIN_LEN,
                                      max_len=MAX_LEN)
    return read(folder, "segments.json"), read(folder, "selection.json"), info


def judged(segments):
    return [s for s in segments if not s.get("fallback")]


def suggestions(segments):
    return [s for s in segments if s.get("fallback")]


def assert_valid_and_distinct(segments, duration):
    for s in segments:
        assert 0 <= s["start"] < s["end"] <= duration
        assert MIN_LEN - 0.5 <= s["end"] - s["start"] <= MAX_LEN + 0.05
        assert 0 <= s["overall"] <= 10
    for i, a in enumerate(segments):
        for b in segments[i + 1:]:
            assert minimum_clips._overlap(a, b) <= minimum_clips.MAX_OVERLAP, (a, b)


def stories(*ranges, score=8):
    """A judge answering only for the first part with these sentence ranges."""
    return FakeJudge(lambda first: [proposal(first + a, first + b, score, title=f"Story {a}")
                                    for a, b in ranges] if first == 0 else [])


# --------------------------------------------------------- level 1 untouched

def test_three_accepted_clips_need_no_suggestions(tmp_path):
    segments, picked, info = run_story(write(tmp_path / "p"),
                                       stories((2, 9), (30, 37), (60, 67)))
    assert len(segments) == 3 and not suggestions(segments)
    assert "fallback" not in picked and info is None


@pytest.mark.parametrize("accepted, added", [(2, 1), (1, 2)])
def test_fewer_accepted_clips_are_topped_up_to_three(tmp_path, accepted, added):
    ranges = [(2, 9), (60, 67)][:accepted]
    segments, picked, info = run_story(write(tmp_path / "p"), stories(*ranges))
    assert len(judged(segments)) == accepted, "the judge's clips are all kept"
    assert len(suggestions(segments)) == added
    assert picked["passing"] == accepted, "passing still counts only real passes"
    assert info["message"].startswith(f"Only {accepted} high-confidence moment")
    assert all(s["confidence"] == "low" and s["fallback"]["label"] == "Lower confidence"
               for s in suggestions(segments))
    assert_valid_and_distinct(segments, 900)


# --------------------------------------------------- the judge accepts nothing

def test_judge_finds_no_moments_three_best_clips_instead(tmp_path):
    segments, picked, info = run_story(write(tmp_path / "p"), FakeJudge(lambda f: []))
    assert picked["diagnostics"]["status"] == "empty", "the verdict itself stays honest"
    assert len(segments) == 3 and len(suggestions(segments)) == 3
    assert info["message"] == ("No high-confidence moments found. Showing the 3 best "
                               "available clips instead.")
    assert all(s["fallback"]["level"] == "rule_based" for s in segments)
    assert_valid_and_distinct(segments, 900)


def test_judge_rejects_every_candidate(tmp_path):
    # the judge's own completeness rating is too low for every story
    incomplete = FakeJudge(lambda first: [{**proposal(first + 2, first + 9),
                                           "coherence_score": 1}] if first == 0 else [])
    segments, picked, _ = run_story(write(tmp_path / "p"), incomplete)
    assert picked["diagnostics"]["status"] == "all_rejected"
    assert len(suggestions(segments)) == 3
    assert_valid_and_distinct(segments, 900)


def test_judge_unavailable_or_failing(tmp_path, monkeypatch):
    monkeypatch.setattr(story.time, "sleep", lambda s: None)

    class Down(FakeJudge):
        def chat_json(self, *a, **k):
            raise llm.LLMError("connection refused")
    segments, picked, _ = run_story(write(tmp_path / "p"), Down(lambda f: []))
    assert picked["diagnostics"]["status"] == "ai_failed"
    assert len(suggestions(segments)) == 3
    assert_valid_and_distinct(segments, 900)


def test_below_threshold_stories_come_first_with_their_real_scores(tmp_path):
    # valid stories under the 5.0 floor: level 2 (relaxed), before rule windows
    weak = stories((2, 9), (60, 67), score=4)
    folder = write(tmp_path / "p")
    story.select(folder, weak, min_len=MIN_LEN, max_len=MAX_LEN)
    review = {(r["start"], r["end"]): r["overall"] for r in read(folder, "selection.json")["review"]}
    assert len(review) == 2 and read(folder, "selection.json")["diagnostics"]["status"] == \
        "below_threshold"
    minimum_clips.ensure_story(folder, min_len=MIN_LEN, max_len=MAX_LEN)
    segments = read(folder, "segments.json")
    relaxed = [s for s in segments if s["fallback"]["level"] == "relaxed"]
    assert len(relaxed) == 2 and len(segments) == 3
    for s in relaxed:
        assert s["overall"] == review[(s["start"], s["end"])], "score never raised"
        assert s["fallback"]["score_source"] == "AI story judge"
    assert not read(folder, "selection.json")["review"], "shown clips leave the review list"


def test_rule_based_suggestions_keep_their_exact_scores(tmp_path):
    folder = write(tmp_path / "p")
    pool = {(round(c["start"], 2), round(c["end"], 2)): c["overall"]
            for c in minimum_clips.rule_pool(folder, MIN_LEN, MAX_LEN, talk(900))}
    segments, _, _ = run_story(folder, FakeJudge(lambda f: []))
    for s in segments:
        assert s["overall"] == pool[(round(s["start"], 2), round(s["end"], 2))]


# ------------------------------------------------------------ quality rules

def test_no_duplicate_or_near_identical_suggestions(tmp_path):
    # many overlapping windows of one moment, plus repeated text elsewhere
    pool = [{"start": 100.0 + i, "end": 140.0 + i, "overall": 6.0 - i / 100,
             "text": "the same chase again"} for i in range(20)]
    pool += [{"start": 500.0, "end": 540.0, "overall": 5.0, "text": "the same chase again"},
             {"start": 700.0, "end": 740.0, "overall": 4.0, "text": "a different heist"}]
    added, _ = minimum_clips.top_up([], [("rule_based", "test", pool)], 3, talk(900),
                                    duration=900, min_len=MIN_LEN, max_len=MAX_LEN)
    picks = [a["_source"] for a in added]
    assert [p["start"] for p in picks] == [100.0, 700.0], "one per moment, no repeated text"


def test_suggestions_spread_across_the_video(tmp_path):
    segments, _, _ = run_story(write(tmp_path / "p"), FakeJudge(lambda f: []))
    thirds = {min(2, int((s["start"] + s["end"]) / 2 / 900 * 3)) for s in segments}
    assert thirds == {0, 1, 2}


def test_silent_break_and_out_of_range_windows_are_never_suggested():
    words = talk(900)
    loud_but_silent = {"start": 10.0, "end": 50.0, "overall": 9.0}
    pool = [{"start": 850.0, "end": 905.0, "overall": 9.9},          # past the end
            {"start": 100.0, "end": 105.0, "overall": 9.8},          # too short
            {"start": 300.0, "end": 340.0, "overall": 9.7},          # break screen
            {"start": 600.0, "end": 640.0, "overall": 9.6}]          # static: fine
    scenes = [{"start": 290.0, "end": 350.0, "label": "loading"},
              {"start": 590.0, "end": 650.0, "label": "static"}]
    silent = [w for w in words if not 10 <= w["start"] < 50]
    added, skipped = minimum_clips.top_up(
        [], [("rule_based", "t", pool + [loud_but_silent])], 3, silent, scenes, 900,
        MIN_LEN, MAX_LEN)
    assert [a["_source"]["start"] for a in added] == [600.0]
    assert skipped == {"outside the source video": 1, "shorter than the 15 s minimum": 1,
                       "mostly a break screen (menu, loading, BRB...)": 1,
                       "mostly silent": 1}


def test_short_video_explains_the_limit_instead_of_inventing_clips(tmp_path):
    segments, picked, info = run_story(write(tmp_path / "p", seconds=20),
                                       FakeJudge(lambda f: []))
    assert len(segments) <= 1
    assert "too short for 3 separate clips of at least 15 s" in info["limitation"]
    assert_valid_and_distinct(segments, 20)


def test_silent_video_has_no_suggestions_and_says_why(tmp_path):
    words = [w for w in talk(300) if w["start"] < 4]            # one sentence, then silence
    segments, _, info = run_story(write(tmp_path / "p", seconds=300, words=words),
                                  FakeJudge(lambda f: []))
    assert segments == []
    assert "No clips were invented" in info["limitation"]


def test_user_clip_cap_below_three_is_respected(tmp_path):
    segments, picked, _ = run_story(write(tmp_path / "p"), stories((2, 9)), max_clips=1)
    assert len(segments) == 1 and not suggestions(segments) and "fallback" not in picked


def test_policy_is_applied_once(tmp_path):
    folder = write(tmp_path / "p")
    segments, _, info = run_story(folder, FakeJudge(lambda f: []))
    again = minimum_clips.ensure_story(folder, min_len=MIN_LEN, max_len=MAX_LEN)
    assert again == info and read(folder, "segments.json") == segments


# ------------------------------------------------------------ automatic mode

def automatic_folder(tmp_path):
    folder = write(tmp_path / "auto")
    score_clips.discover(folder, min_len=MIN_LEN, max_len=MAX_LEN)
    return folder


def test_automatic_mode_without_high_confidence_clips(tmp_path):
    folder = automatic_folder(tmp_path)
    scores = {(round(c["start"], 2), round(c["end"], 2)): c["overall"]
              for c in score_clips.load_candidates(folder)[0]}
    assert max(scores.values()) < 9.9
    segments, _ = score_clips.select(folder, min_score=9.9, min_len=MIN_LEN,
                                     max_len=MAX_LEN, minimum=True)
    picked = read(folder, "selection.json")
    assert picked["passing"] == 0 and len(segments) == 3
    assert picked["fallback"]["message"].startswith("No high-confidence moments found")
    for s in segments:
        assert s["fallback"] and s["overall"] == scores[(round(s["start"], 2),
                                                         round(s["end"], 2))]
    assert_valid_and_distinct(segments, 900)


def test_command_line_selection_is_unchanged_without_the_policy(tmp_path):
    folder = automatic_folder(tmp_path)
    segments, _ = score_clips.select(folder, min_score=9.9, min_len=MIN_LEN, max_len=MAX_LEN)
    assert segments == [] and "fallback" not in read(folder, "selection.json")


def test_automatic_mode_keeps_passing_clips_and_adds_the_rest(tmp_path):
    folder = automatic_folder(tmp_path)
    best = max(c["overall"] for c in score_clips.load_candidates(folder)[0])
    segments, _ = score_clips.select(folder, min_score=best, min_len=MIN_LEN,
                                     max_len=MAX_LEN, minimum=True)
    assert len(judged(segments)) >= 1 and len(segments) >= 3
    assert all(s["overall"] >= best for s in judged(segments))


# ----------------------------------------------------------- end to end

def test_story_project_renders_three_clips_when_the_judge_finds_nothing(tmp_path,
                                                                        monkeypatch):
    video = _video(tmp_path / "game.mp4", 60)
    words = talk(60)

    def whisper(video_path, workdir, *a, **k):
        projects.atomic_json(workdir / "transcript.json", {
            "video": str(video_path), "duration": 60.0, "words": words, "segments": []})
    monkeypatch.setattr(projects.dt, "transcribe", whisper)
    judge = FakeJudge(lambda first: [])
    monkeypatch.setattr(story, "available", lambda options: judge)
    state = projects.create_project(tmp_path / "projects", str(video),
                                    {"clip_mode": "story", "min_len": 15})
    path = projects.project_path(tmp_path / "projects", state["id"])
    state = projects.run_project(path, action="all")
    assert state["status"] == "complete", state.get("error")
    clips = sorted((path / "clips").glob("*.mp4"))
    assert len(clips) == 3, "three valid clips rendered through the normal pipeline"
    segments = read(path, "segments.json")
    assert all(s["fallback"] for s in segments)
    assert_valid_and_distinct(segments, 60.0)
    calls = len(judge.calls)
    projects.run_project(path, action="prepare")
    assert len(judge.calls) == calls, "no repeated AI calls: the selection is cached"


def old_project(tmp_path, monkeypatch):
    """A story project whose selection was made before the policy existed."""
    video = _video(tmp_path / "game.mp4", 60)
    words = talk(60)

    def whisper(video_path, workdir, *a, **k):
        projects.atomic_json(workdir / "transcript.json", {
            "video": str(video_path), "duration": 60.0, "words": words, "segments": []})
    monkeypatch.setattr(projects.dt, "transcribe", whisper)
    judge = FakeJudge(lambda first: [])
    monkeypatch.setattr(story, "available", lambda options: judge)
    state = projects.create_project(tmp_path / "projects", str(video),
                                    {"clip_mode": "story", "min_len": 15})
    path = projects.project_path(tmp_path / "projects", state["id"])
    policy = {"on": False}                    # the old behaviour: no policy yet
    real = minimum_clips.ensure_story
    monkeypatch.setattr(minimum_clips, "ensure_story",
                        lambda *a, **k: real(*a, **k) if policy["on"] else None)
    projects.run_project(path, action="prepare")
    policy["on"] = True
    return path, judge


def test_cached_empty_selection_gets_suggestions_without_judging_again(tmp_path,
                                                                      monkeypatch):
    path, judge = old_project(tmp_path, monkeypatch)
    assert read(path, "segments.json") == [] and "fallback" not in read(path, "selection.json")
    calls = len(judge.calls)
    projects.run_project(path, action="prepare")              # Find clips again
    assert len(judge.calls) == calls, "the cached selection is reused, no AI call"
    segments = read(path, "segments.json")
    assert len(segments) == 3 and all(s["fallback"] for s in segments)


def test_cached_selection_with_edited_clips_is_left_alone(tmp_path, monkeypatch):
    path, _ = old_project(tmp_path, monkeypatch)
    edited = [{"start": s, "end": s + 16.0, "hook": f"My clip {s}", "overall": 4.0,
               "duration": 16.0} for s in (0.0, 20.0, 40.0)]
    (path / "segments.json").write_text(json.dumps(edited), encoding="utf-8")
    projects.run_project(path, action="prepare")
    assert read(path, "segments.json") == edited
    assert "fallback" not in read(path, "selection.json")


# ------------------------------------------------- campaign aspect requirement

def aspect_ctx(instruction, value):
    return {"requirements": [{"id": "r1", "category": "editing.aspect_ratio",
                              "instruction": instruction, "value": value, "type": "hard",
                              "applies_to": [], "status": "confirmed"}],
            "campaign": {}}


@pytest.mark.parametrize("instruction, value, aspect", [
    ("Vertical 9:16 video", "9:16", "9:16"),
    ("Post in landscape", "Post in landscape", "16:9"),
    ("Square format", "", "1:1"),
    ("Use 16:9", "New requirement", "16:9"),       # a ratio in the instruction is read
])
def test_aspect_requirement_maps_to_a_supported_ratio(instruction, value, aspect):
    settings, notes, sources = campaign_render.derive(aspect_ctx(instruction, value))
    assert settings["aspect"] == aspect and sources["aspect"] == instruction
    assert not [n for n in notes if "spect" in n]


def test_placeholder_aspect_requirement_is_reported_not_misread():
    ctx = aspect_ctx("New requirement", "New requirement")
    before = json.dumps(ctx, sort_keys=True)
    settings, notes, _ = campaign_render.derive(ctx)
    assert settings["aspect"] == "9:16"
    note = next(n for n in notes if "spect" in n)
    assert "states no ratio" in note and "'New requirement' is not one" not in note
    assert json.dumps(ctx, sort_keys=True) == before, "the requirement is never rewritten"


def test_unsupported_ratio_is_still_named():
    _, notes, _ = campaign_render.derive(aspect_ctx("Use 4:5", "4:5"))
    assert any("Aspect ratio '4:5' is not one Chopify renders" in n for n in notes)


def test_aspect_words_are_normalized():
    assert cr.normalize("editing.aspect_ratio", "vertical video")[0] == "9:16"
    assert cr.normalize("editing.aspect_ratio", "9x16")[0] == "9:16"
    assert cr.normalize("editing.aspect_ratio", "New requirement")[0] == "New requirement"


# ------------------------------------------------- user edits are never touched

def test_export_of_edited_clips_never_adds_or_reorders_clips(tmp_path, monkeypatch):
    """Export (find + render on a cached selection) uses the user's own list:
    picking clip 2 renders the user's clip 2, never a suggestion in between."""
    path, _ = old_project(tmp_path, monkeypatch)
    edited = [{"start": 0.0, "end": 16.0, "hook": "My first", "overall": 4.0,
               "duration": 16.0, "rank": 1},
              {"start": 40.0, "end": 56.0, "hook": "My second", "overall": 4.0,
               "duration": 16.0, "rank": 2}]
    (path / "segments.json").write_text(json.dumps(edited), encoding="utf-8")
    calls = []
    policy = minimum_clips.ensure_story
    monkeypatch.setattr(minimum_clips, "ensure_story",
                        lambda *a, **k: calls.append(a) or policy(*a, **k))
    state = projects.run_project(path, action="all", pick="2")   # Export
    assert state["status"] == "complete", state.get("error")
    assert calls == [], "rendering never changes the clip list"
    assert read(path, "segments.json") == edited
    assert "fallback" not in read(path, "selection.json")
    assert len(list((path / "clips").glob("*.mp4"))) == 1


def test_clips_deleted_after_the_policy_are_not_suggested_again(tmp_path):
    folder = write(tmp_path / "p")
    segments, picked, _ = run_story(folder, stories((2, 9), (40, 47), (80, 87)))
    assert len(judged(segments)) == 3 and picked["minimum_policy"] == minimum_clips.VERSION
    kept = segments[:2]                               # the user deletes one clip
    (folder / "segments.json").write_text(json.dumps(kept), encoding="utf-8")
    minimum_clips.ensure_story(folder, min_len=MIN_LEN, max_len=MAX_LEN)
    assert read(folder, "segments.json") == kept


def test_automatic_selection_records_the_policy(tmp_path):
    folder = automatic_folder(tmp_path)
    score_clips.select(folder, min_score=0, min_len=MIN_LEN, max_len=MAX_LEN, minimum=True)
    assert read(folder, "selection.json")["minimum_policy"] == minimum_clips.VERSION


def test_existing_clips_keep_their_rank_and_fields(tmp_path):
    folder = write(tmp_path / "p")
    mine = {"start": 300.0, "end": 330.0, "hook": "Mine", "overall": 6.5,
            "duration": 30.0, "rank": 7}
    (folder / "segments.json").write_text(json.dumps([mine]), encoding="utf-8")
    (folder / "selection.json").write_text(json.dumps({}), encoding="utf-8")
    minimum_clips.ensure_story(folder, min_len=MIN_LEN, max_len=MAX_LEN)
    segments = read(folder, "segments.json")
    assert len(segments) == 3 and mine in segments
    assert sorted(s["rank"] for s in suggestions(segments)) == [8, 9]


def test_campaign_excluded_moments_are_never_suggested(tmp_path):
    folder = write(tmp_path / "p")
    forbidden = {"start": 0.0, "end": 450.0}
    (folder / "segments.json").write_text("[]", encoding="utf-8")
    (folder / "selection.json").write_text(json.dumps({"campaign": {"excluded": [
        {**forbidden, "hook": "x", "why": "shows a competitor"}]}}), encoding="utf-8")
    minimum_clips.ensure_story(folder, min_len=MIN_LEN, max_len=MAX_LEN)
    segments = read(folder, "segments.json")
    assert len(segments) == 3
    for s in segments:
        touching = min(s["end"], forbidden["end"]) - max(s["start"], forbidden["start"])
        assert touching <= minimum_clips.EXCLUDED_TOLERANCE, s
    assert read(folder, "selection.json")["fallback"]["skipped"]["excluded by the campaign"] > 0
