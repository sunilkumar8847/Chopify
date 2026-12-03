"""Real-browser tests (headless Edge/Chrome) of the minimum-three clips policy
in Clip Studio and of "Add and find campaign clips" opening the new project.

Real Studio, real projects and pipeline; only Whisper and the AI judge are
fakes. No publishing and no network AI."""
import json

import pytest

import projects
import story
from browser import Browser, find_browser
from test_campaign_discovery import _video, approved_campaign
from test_campaign_production_browser import open_production, studio  # noqa: F401
from test_story import FakeJudge, talk

pytestmark = pytest.mark.skipif(find_browser() is None, reason="no Edge/Chrome installed")


@pytest.fixture(scope="module")
def browser():
    b = Browser()
    yield b
    b.close()


def fake_pipeline(monkeypatch, judge):
    """Whisper writes a 60 s transcript; the AI judge is ``judge``."""
    words = talk(60)

    def whisper(video_path, workdir, *a, **k):
        projects.atomic_json(workdir / "transcript.json", {
            "video": str(video_path), "duration": 60.0, "words": words, "segments": []})
    monkeypatch.setattr(projects.dt, "transcribe", whisper)
    monkeypatch.setattr(story, "available", lambda options: judge)


def project_dirs(root):
    return sorted(p.name for p in root.iterdir() if (p / "project.json").exists()) \
        if root.exists() else []


# ------------------------------------------------- lower-confidence clips in Studio

def test_fallback_clips_are_labelled_with_their_real_scores(browser, studio, tmp_path,
                                                            monkeypatch):
    fake_pipeline(monkeypatch, FakeJudge(lambda first: []))       # the judge finds nothing
    video = _video(tmp_path / "game.mp4", 60)
    state = projects.create_project(tmp_path / "projects", str(video),
                                    {"clip_mode": "story", "min_len": 15})
    path = projects.project_path(tmp_path / "projects", state["id"])
    projects.run_project(path, action="prepare")
    segments = json.loads((path / "segments.json").read_text(encoding="utf-8"))
    assert len(segments) == 3

    httpd = studio()
    browser.goto(httpd.base + "/", wait_for="typeof state !== 'undefined' && state.token")
    browser.evaluate(f"selectProject('{path.name}')", await_promise=True)
    browser.wait("document.querySelectorAll('#candidates .candidate').length === 3")
    summary = browser.evaluate("document.querySelector('#selection-summary').textContent")
    assert "No high-confidence moments found. Showing the 3 best available clips instead." \
        in summary
    tags = browser.evaluate("[...document.querySelectorAll('#candidates "
                            "[data-confidence=\"low\"]')].map(e => e.textContent)")
    assert tags == ["Lower confidence"] * 3
    pills = browser.evaluate("[...document.querySelectorAll('#candidates .score-pill')]"
                             ".map(e => e.textContent)")
    assert pills == [f"{s['overall']:.1f}/10" for s in segments], "scores shown as they are"
    headline = browser.evaluate("document.querySelector('#discovery-headline').textContent")
    assert "found no moments" not in headline
    assert "No high-confidence moments found" in headline
    assert not browser.exceptions, browser.exceptions


# --------------------------------------------- Add and find campaign clips

ADD = "document.querySelector('#prod-add-video')"


def watch_videos_answers(browser):
    """Record what the server answers to POST .../videos (the real project id)."""
    browser.evaluate("""(() => { if (window.__videos) return; window.__videos = [];
      const original = window.fetch;
      window.fetch = async (...args) => {
        const response = await original(...args);
        if (String(args[0]).endsWith('/videos'))
          response.clone().json().then((j) => window.__videos.push(j));
        return response; }; })()""")


def test_add_video_opens_the_new_project_by_its_returned_id(browser, studio, tmp_path,
                                                            monkeypatch):
    fake_pipeline(monkeypatch, FakeJudge(lambda first: []))
    ctx = approved_campaign()
    video = _video(tmp_path / "match.mp4", 60)
    root = tmp_path / "projects"
    httpd = studio()
    open_production(browser, httpd.base, ctx["id"])
    watch_videos_answers(browser)
    browser.evaluate(f"document.querySelector('#prod-source-input').value = {json.dumps(str(video))}")
    before = len(browser.api_requests("/videos"))
    # the button is disabled with a loading label while the request runs, and
    # neither a second click nor a re-enabled double click creates a second project
    busy = browser.evaluate(f"""(() => {{ const b = {ADD}; b.click();
        const s = [b.disabled, b.textContent, b.getAttribute('aria-busy')];
        b.click(); b.disabled = false; b.click(); return s; }})()""")
    assert busy == [True, "Adding video…", "true"]
    browser.wait("document.querySelector('#project-view') && "
                 "!document.querySelector('#project-view').hidden", timeout=30)
    browser.wait("window.__videos.length === 1")
    answer = browser.evaluate("window.__videos[0]")
    assert project_dirs(root) == [answer["id"]], "exactly one project was created"
    assert browser.evaluate("state.id") == answer["id"], "navigated by the server's id"
    assert len(browser.api_requests("/videos")) - before == 1, "one request for three clicks"
    browser.wait(f"document.querySelector('#project-title').textContent !== ''")
    path = projects.project_path(root, answer["id"])
    assert projects.read_project(path)["campaign"]["id"] == ctx["id"], "campaign link kept"
    # the project view shows its real status and workflow, and its clips when done
    browser.wait("state.detail && state.detail.project.status === 'review'", timeout=90)
    browser.evaluate(f"selectProject('{answer['id']}')", await_promise=True)
    found = json.loads((path / "segments.json").read_text(encoding="utf-8"))
    assert found, "candidate clips to review (campaign limits 20-45 s in a 60 s video)"
    browser.wait(f"document.querySelectorAll('#candidates .candidate').length === {len(found)}")
    assert browser.evaluate("document.querySelector('#status').textContent")

    # a retry of the request that already succeeded returns the same project
    again = browser.evaluate(f"api('/api/campaigns/{ctx['id']}/videos', "
                             f"{{ source: {json.dumps(str(video))} }})", await_promise=True)
    assert again["id"] == answer["id"] and again["existing"] is True
    assert project_dirs(root) == [answer["id"]]

    # back on the Campaigns page the linked project is listed
    browser.evaluate("document.querySelector('#open-campaigns').click()")
    browser.wait("!document.querySelector('#campaigns-view').hidden")
    browser.wait(f"campaignState.current && campaignState.current.id === '{ctx['id']}'")
    browser.evaluate("document.querySelector('#tab-production').click()")
    browser.wait("!document.querySelector('#campaign-prod').hidden")
    browser.wait(f"document.querySelector('#prod-projects').innerHTML.includes('{answer['id']}')",
                 timeout=20)
    assert not browser.exceptions, browser.exceptions


def test_failed_add_stays_on_the_campaign_and_shows_the_error(browser, studio, tmp_path):
    ctx = approved_campaign()
    httpd = studio()
    open_production(browser, httpd.base, ctx["id"])
    missing = str(tmp_path / "missing.mp4")
    browser.evaluate(f"document.querySelector('#prod-source-input').value = {json.dumps(missing)}")
    browser.evaluate(f"{ADD}.click()")
    browser.wait("!document.querySelector('#prod-error').hidden")
    error = browser.evaluate("document.querySelector('#prod-error').textContent")
    assert error == f"Video file does not exist: {missing}", "the server's actual error"
    assert not browser.evaluate("document.querySelector('#campaigns-view').hidden")
    assert browser.evaluate("document.querySelector('#project-view').hidden")
    assert browser.evaluate("state.id") is None, "no navigation after a failure"
    assert browser.evaluate(f"[{ADD}.disabled, {ADD}.textContent]") == \
        [False, "Add and find campaign clips"]
    assert browser.evaluate("document.querySelector('#prod-source-input').value") == missing, \
        "what you typed is kept for a retry"
    assert project_dirs(tmp_path / "projects") == []
    assert not browser.exceptions, browser.exceptions
