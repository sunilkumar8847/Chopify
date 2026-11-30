"""Phase 12: campaign-aware clip discovery (mocked AI judge, real story pipeline)."""
import json
import subprocess

import pytest

import campaign_context
import campaign_production
import campaign_requirements as cr
import campaigns
import projects
import story
from test_campaign_requirements import FakeAI
from test_story import FakeJudge, proposal, talk

BRIEF = """Clips must show a clutch round win in a shooter game.
Clips must start with a strong hook in the first 3 seconds.
Clips must be at least 20 seconds long.
Clips must be no longer than 45 seconds.
Do not use clips that show gambling or betting.
"""


def approved_campaign(brief=BRIEF, name="Clutch campaign"):
    c = campaigns.create({"name": name, "brief": brief, "platforms": ["youtube"]})
    doc = cr.analyze(c["id"], generate=FakeAI())
    cr.approve(c["id"], doc["revision"])
    return campaign_context.load(c["id"])


def fit(first, last, score=7, campaign_score=8, matched=("C1",), unmet=(), excluded=False,
        evidence=None, title="Clutch round"):
    return {**proposal(first, last, score, title=title), "campaign_score": campaign_score,
            "matched": list(matched), "unmet": list(unmet), "excluded": excluded,
            "campaign_why": "Shows the clutch win.",
            "evidence": list(evidence if evidence is not None else [first])}


@pytest.fixture
def folder(tmp_path):
    f = tmp_path / "p"
    f.mkdir()
    (f / "transcript.json").write_text(json.dumps({"words": talk(), "duration": 900.0}),
                                       encoding="utf-8")
    return f


# ------------------------------------------------------- requirement loading

def test_context_prefers_approved_requirements_then_confirmed_draft_then_none():
    ctx = approved_campaign()
    assert ctx["source"] == "approved" and ctx["requirements"]
    assert campaign_context.duration_limits(ctx) == (20.0, 45.0)
    block = campaign_context.prompt_block(ctx)
    assert "C1 [MUST]" in block and "at least 20 s and at most 45 s" in block

    draft_c = campaigns.create({"name": "Draft", "brief": BRIEF})
    doc = cr.analyze(draft_c["id"], generate=FakeAI())
    draft_ctx = campaign_context.load(draft_c["id"])
    assert draft_ctx["source"] == "draft"
    assert len(draft_ctx["requirements"]) == sum(
        r["status"] == "confirmed" and bool(r["quote_found"]) for r in doc["requirements"])
    assert "not approved" in draft_ctx["notes"][0]

    none_c = campaigns.create({"name": "None", "brief": "Only clips of the final boss."})
    none_ctx = campaign_context.load(none_c["id"])
    assert none_ctx["source"] == "none" and none_ctx["requirements"] == []
    assert campaign_context.duration_limits(none_ctx) == (None, None)       # nothing invented
    assert "Only clips of the final boss." in campaign_context.prompt_block(none_ctx)
    assert len({ctx["digest"], draft_ctx["digest"], none_ctx["digest"]}) == 3


# ------------------------------------------------------------- discovery

def test_campaign_relevance_ranks_and_requirements_are_reported(folder):
    ctx = approved_campaign()
    judge = FakeJudge(lambda first: [
        fit(first + 2, first + 6, score=8, campaign_score=2, matched=(), unmet=("C1",),
            title="Funny but off-topic"),
        fit(first + 20, first + 24, score=6, campaign_score=9, matched=("C1", "C2"),
            evidence=[first + 20, first + 23, first + 99], title="Clutch win"),
    ] if first == 0 else [])
    stats = story.select(folder, judge, min_len=20, max_len=45, campaign=ctx)
    assert "CAMPAIGN: Clutch campaign" in judge.calls[0]
    segments = json.loads((folder / "segments.json").read_text(encoding="utf-8"))
    best = max(segments, key=lambda s: s["overall"])
    assert best["hook"] == "Clutch win"
    fit_info = best["campaign"]
    assert [m["ref"] for m in fit_info["matched"]] == ["C1", "C2"]
    assert fit_info["matched"][0]["id"] == ctx["requirements"][0]["id"]
    assert [e["sentence"] for e in fit_info["evidence"]] == [20, 23]          # 99 is outside
    sents = story.sentences(story.clean_words(talk()))
    assert fit_info["evidence"][0]["text"] == sents[20]["text"]              # real transcript
    assert fit_info["coverage"] == 1.0 and fit_info["relevance"] == 9
    assert stats["campaign"]["requirements_source"] == "approved"
    for s in segments:
        assert 0 <= s["start"] < s["end"] <= 900 and 20 <= s["duration"] <= 45.5


def test_unknown_ids_overlaps_and_exclusions(folder):
    ctx = approved_campaign()
    judge = FakeJudge(lambda first: [
        fit(first + 2, first + 6, matched=("C1", "C77"), title="Main"),
        fit(first + 2, first + 6, matched=("C1",), title="Same again"),
        fit(first + 30, first + 34, excluded=True, title="Betting clip"),
    ] if first == 0 else [])
    stats = story.select(folder, judge, min_len=20, max_len=45, campaign=ctx)
    segments = json.loads((folder / "segments.json").read_text(encoding="utf-8"))
    assert [s["hook"] for s in segments] == ["Main"]
    assert any("C77" in n for n in segments[0]["campaign"]["notes"])
    assert stats["duplicates_removed"] == 1
    assert [e["hook"] for e in stats["campaign"]["excluded"]] == ["Betting clip"]


def test_campaign_answers_are_cached_separately_from_normal_story_mode(folder):
    ctx = approved_campaign()
    judge = FakeJudge(lambda first: [fit(first + 2, first + 6)] if first == 0 else [])
    story.select(folder, judge, min_len=20, max_len=45, campaign=ctx)
    calls = len(judge.calls)
    story.select(folder, judge, min_len=20, max_len=45, campaign=ctx)
    assert len(judge.calls) == calls                                        # reused
    plain = FakeJudge(lambda first: [proposal(first + 2, first + 6)] if first == 0 else [])
    story.select(folder, plain, min_len=20, max_len=45)
    assert plain.calls and "CAMPAIGN" not in plain.calls[0]                 # normal prompt
    segments = json.loads((folder / "segments.json").read_text(encoding="utf-8"))
    assert all("campaign" not in s for s in segments)


def test_ai_errors_and_quota_are_reported_not_fatal(folder):
    import llm
    ctx = approved_campaign()

    class Failing(FakeJudge):
        def chat_json(self, system, user, schema=None):
            self.calls.append(user)
            raise llm.LLMError("Groq rate limit: daily tokens used up")
    judge = Failing(lambda first: [])
    story.judge_chunks.__defaults__                                       # (sleep is injected below)
    proposals, warnings = story.judge_chunks(folder, judge, story.sentences(
        story.clean_words(talk())), "t", sleep=lambda s: None, campaign=ctx)
    assert proposals == [] and warnings and "daily tokens" in warnings[0]


def test_malformed_campaign_fields_are_handled(folder):
    ctx = approved_campaign()
    bad = {**fit(2, 6), "campaign_score": 55, "matched": "C1", "evidence": ["x", None]}
    sents = story.sentences(story.clean_words(talk()))
    c = story.build({**bad, "chunk": [0, 60]}, sents, story.clean_words(talk()), [],
                    20, 45, 900, ctx)
    assert c["campaign"]["relevance"] == 0 and c["campaign"]["evidence"] == []
    assert any("no valid campaign score" in n for n in c["campaign"]["notes"])


# ------------------------------------------- project integration and Studio

def _video(path, seconds=60):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                    f"testsrc2=size=640x360:rate=25:duration={seconds}", "-f", "lavfi", "-i",
                    f"sine=frequency=440:duration={seconds}", "-shortest", "-c:v", "libx264",
                    "-preset", "ultrafast", "-c:a", "aac", str(path)], check=True)
    return path


def campaign_project(tmp_path, monkeypatch, ctx, stories):
    """A real project over a real local video; only Whisper and the AI judge are fakes."""
    video = _video(tmp_path / "match.mp4", 60)
    words = talk(60)

    def whisper(video_path, workdir, *a, **k):
        projects.atomic_json(workdir / "transcript.json", {
            "video": str(video_path), "duration": 60.0, "words": words, "segments": []})
    monkeypatch.setattr(projects.dt, "transcribe", whisper)
    judge = FakeJudge(stories)
    monkeypatch.setattr(story, "available", lambda options: judge)
    state = projects.create_project(tmp_path / "projects", str(video),
                                    {"clip_mode": "story", "min_len": 15})
    path = projects.project_path(tmp_path / "projects", state["id"])
    projects.set_campaign(path, ctx["id"])
    return path, judge


def test_linked_project_runs_campaign_discovery_with_campaign_limits(tmp_path, monkeypatch):
    ctx = approved_campaign()
    path, judge = campaign_project(tmp_path, monkeypatch, ctx,
                                   lambda first: [fit(first + 1, first + 3, title="Clutch")]
                                   if first == 0 else [])
    state = projects.run_project(path, action="prepare")
    assert state["status"] == "review"
    assert "CAMPAIGN: Clutch campaign" in judge.calls[0]
    segments = json.loads((path / "segments.json").read_text(encoding="utf-8"))
    assert segments and all(20 <= s["duration"] <= 45.5 for s in segments)  # campaign limits
    assert segments[0]["campaign"]["campaign_id"] == ctx["id"]
    view = campaign_production.candidates(path, ctx["id"])
    assert view["campaign_selection"] and view["items"][0]["matched"][0]["ref"] == "C1"
    assert view["items"][0]["number"] == 1
    # unlinking returns to normal story discovery (new selection, no campaign fields)
    projects.set_campaign(path, None)
    plain = FakeJudge(lambda first: [proposal(first + 1, first + 3)] if first == 0 else [])
    monkeypatch.setattr(story, "available", lambda options: plain)
    projects.run_project(path, action="prepare")
    segments = json.loads((path / "segments.json").read_text(encoding="utf-8"))
    assert plain.calls and all("campaign" not in s for s in segments)


def test_impossible_campaign_length_rules_are_reported(tmp_path, monkeypatch):
    # min > max cannot be approved (Phase 11 conflict); an unapproved draft still
    # carries both confirmed values, and discovery must refuse instead of guessing.
    c = campaigns.create({"name": "Impossible", "brief": "Clips must be at least 90 seconds "
                          "long.\nClips must be no longer than 30 seconds.\n"})
    cr.analyze(c["id"], generate=FakeAI())
    ctx = campaign_context.load(c["id"])
    assert ctx["source"] == "draft" and campaign_context.duration_limits(ctx) == (90.0, 30.0)
    path, judge = campaign_project(tmp_path, monkeypatch, ctx, lambda first: [])
    with pytest.raises(ValueError, match="Clip length conflict"):
        projects.run_project(path, action="prepare")
    assert judge.calls == []                                                # no AI spent


def test_studio_production_routes(tmp_path, monkeypatch):
    import threading
    import urllib.request
    import dashboard
    ctx = approved_campaign()
    path, judge = campaign_project(tmp_path, monkeypatch, ctx,
                                   lambda first: [fit(first + 1, first + 3)] if first == 0 else [])
    projects.set_campaign(path, None)

    def in_process(self, folder, action, preview, pick, on_child=None):
        projects.run_project(folder, action=action, preview=preview, pick=pick)
        return 0                         # Studio normally runs this in a child process
    monkeypatch.setattr(dashboard.Studio, "_run", in_process)
    httpd = dashboard.make_server(tmp_path / "projects", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_port}"

    def call(route, data=None):
        req = urllib.request.Request(base + route, data=json.dumps(data).encode()
                                     if data is not None else None,
                                     headers={"X-Chopify-Token": httpd.app.token,
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)
    try:
        status, data = call(f"/api/campaigns/{ctx['id']}/production")
        assert status == 200 and data["projects"] == []
        assert data["other_projects"][0]["id"] == path.name
        status, _ = call(f"/api/campaigns/{ctx['id']}/discover", {"project_id": path.name})
        assert status == 400                                               # not linked yet
        status, _ = call(f"/api/campaigns/{ctx['id']}/associate", {"project_id": path.name})
        assert status == 200
        status, _ = call(f"/api/campaigns/{ctx['id']}/discover", {"project_id": path.name})
        assert status == 202
        import time
        for _ in range(200):
            _, data = call(f"/api/campaigns/{ctx['id']}/production")
            p = data["projects"][0]
            if not p["busy"] and p["status"] == "review":
                break
            time.sleep(0.1)
        assert p["status"] == "review", p
        assert p["candidates"]["campaign_selection"]
        assert p["candidates"]["items"][0]["matched"]
        status, _ = call(f"/api/campaigns/{ctx['id']}/videos", {"source": ""})
        assert status == 400
    finally:
        httpd.shutdown()
        httpd.server_close()
        httpd.app.close()
        thread.join()


def test_campaign_lengths_fit_new_story_defaults_inside_the_campaign_range():
    # Regression: the 75-120 s story defaults made every new project of a
    # short-clip campaign (e.g. 10-45 s) fail with "Clip length conflict".
    defaults = {**projects.NEW_PROJECT_DEFAULTS}
    fitted = projects.campaign_lengths(defaults, (10, 45))
    assert (fitted["min_len"], fitted["max_len"]) == (15, 45)
    assert projects.campaign_lengths(defaults, (20, 45))["min_len"] == 20
    assert projects.campaign_lengths(defaults, (None, 30))["min_len"] == 15
    long = projects.campaign_lengths(defaults, (90, None))
    assert (long["min_len"], long["max_len"]) == (90, 120)
    roomy = projects.campaign_lengths(defaults, (None, 180))       # the defaults already fit
    assert (roomy["min_len"], roomy["max_len"]) == (75, 120)
    assert projects.campaign_lengths(defaults, (None, None)) == defaults
    # Lengths the user chose are kept; discovery then reports the conflict.
    chosen = projects.campaign_lengths({**defaults, "min_len": 75}, (10, 45), chosen=("min_len",))
    assert (chosen["min_len"], chosen["max_len"]) == (75, 45)


def test_new_campaign_video_gets_lengths_that_fit_the_campaign(tmp_path, monkeypatch):
    import threading
    import urllib.request
    import dashboard
    ctx = approved_campaign()                       # at least 20 s, at most 45 s
    monkeypatch.setattr(dashboard.Studio, "_run", lambda *a, **k: 0)   # no pipeline run
    first, second = _video(tmp_path / "a.mp4", 2), _video(tmp_path / "b.mp4", 3)
    httpd = dashboard.make_server(tmp_path / "projects", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def add(source, options=None):
        body = {"source": str(source), **({"options": options} if options else {})}
        req = urllib.request.Request(
            f"http://127.0.0.1:{httpd.server_port}/api/campaigns/{ctx['id']}/videos",
            data=json.dumps(body).encode(),
            headers={"X-Chopify-Token": httpd.app.token, "Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            assert r.status == 201
            return json.load(r)["options"]
    try:
        options = add(first)
        assert (options["min_len"], options["max_len"]) == (20, 45)
        options = add(second, {"min_len": 30})                  # the user's choice is kept
        assert (options["min_len"], options["max_len"]) == (30, 45)
    finally:
        httpd.shutdown()
        httpd.server_close()
        httpd.app.close()
        thread.join()
