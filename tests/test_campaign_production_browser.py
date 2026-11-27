"""Real-browser tests of the campaign Production tab (headless Edge/Chrome).

Real Studio, real projects and pipeline; only Whisper and the AI judge are fakes."""
import json
import threading

import pytest

import dashboard
import projects
import story
from browser import Browser, find_browser
from test_campaign_discovery import approved_campaign, campaign_project, fit

pytestmark = pytest.mark.skipif(find_browser() is None, reason="no Edge/Chrome installed")


@pytest.fixture(scope="module")
def browser():
    b = Browser()
    yield b
    b.close()


@pytest.fixture
def studio(tmp_path, monkeypatch):
    def in_process(self, folder, action, preview, pick, on_child=None):
        projects.run_project(folder, action=action, preview=preview, pick=pick)
        return 0
    monkeypatch.setattr(dashboard.Studio, "_run", in_process)

    def start():
        httpd = dashboard.make_server(tmp_path / "projects", port=0)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        httpd.base = f"http://127.0.0.1:{httpd.server_port}"
        httpd.thread = thread
        return httpd
    servers = []

    def make():
        servers.append(start())
        return servers[-1]
    yield make
    for httpd in servers:
        if not getattr(httpd, "stopped", False):
            httpd.shutdown()
        httpd.server_close()
        httpd.app.close()
        httpd.thread.join(5)


def open_production(browser, base, cid):
    browser.goto(base + f"/#campaigns/{cid}", wait_for="typeof state !== 'undefined' && state.token")
    browser.wait("!document.querySelector('#campaign-tabs').hidden")
    browser.evaluate("document.querySelector('#tab-production').click()")
    browser.wait("!document.querySelector('#campaign-prod').hidden")
    browser.wait("document.querySelector('#prod-source').textContent !== ''")


def test_link_discover_and_review_candidates(browser, studio, tmp_path, monkeypatch):
    ctx = approved_campaign()
    path, judge = campaign_project(tmp_path, monkeypatch, ctx, lambda first: [
        fit(first + 1, first + 3, campaign_score=9, matched=("C1",), evidence=[first + 2],
            title="Clutch win")] if first == 0 else [])
    projects.set_campaign(path, None)
    httpd = studio()
    open_production(browser, httpd.base, ctx["id"])
    assert "Approved requirements" in browser.evaluate("document.querySelector('#prod-source').textContent")
    browser.evaluate(f"document.querySelector('#prod-link-select').value = '{path.name}'")
    browser.evaluate("document.querySelector('#prod-link').click()")
    browser.wait(f"document.querySelector('[data-discover=\"{path.name}\"]') !== null")
    browser.evaluate(f"document.querySelector('[data-discover=\"{path.name}\"]').click()")
    browser.wait("document.querySelector('.prod-cand') !== null", timeout=90)
    text = browser.evaluate("document.querySelector('.prod-cands').textContent")
    assert "Clutch win" in text and "campaign fit 9/10" in text and "C1" in text
    assert "Transcript evidence" in text
    sentence = story.sentences(story.clean_words(json.loads(
        (path / "transcript.json").read_text(encoding="utf-8"))["words"]))[2]["text"]
    assert sentence in text                                           # real transcript line
    assert not browser.exceptions, browser.exceptions


def test_edit_settings_render_and_list_campaign_clip(browser, studio, tmp_path):
    from test_campaign_render import campaign_with_logo, probe, render_project
    cid = campaign_with_logo()
    path, _ = render_project(tmp_path, cid)
    httpd = studio()
    open_production(browser, httpd.base, cid)
    browser.wait("document.querySelector('#prod-settings-form') !== null")
    browser.evaluate("""(() => { const f = document.querySelector('#prod-settings-form');
        f.elements['logo.position'].value = 'bottom-left';
        f.elements['resolution'].value = '720x1280';
        f.dispatchEvent(new Event('input', {bubbles: true})); })()""")
    browser.evaluate("document.querySelector('#prod-settings-save').click()")
    browser.wait("document.querySelector('#notice').textContent.includes('Edit settings saved')")
    import campaign_render
    assert campaign_render.load(cid)["settings"]["logo"]["position"] == "bottom-left"
    browser.evaluate(f"document.querySelector('[data-cands=\"{path.name}\"]').open = true")
    browser.evaluate(f"document.querySelector('[data-pick=\"{path.name}\"][value=\"1\"]').click()")
    browser.evaluate(f"document.querySelector('[data-render=\"{path.name}\"]').click()")
    browser.wait("document.querySelectorAll('.prod-clip').length === 1", timeout=120)
    clip = next((path / "clips").glob("*.mp4"))
    assert (probe(clip)["width"], probe(clip)["height"]) == (720, 1280)
    assert "Clutch round" in browser.evaluate("document.querySelector('.prod-clip').textContent")
    assert browser.evaluate("document.querySelector('.prod-clip img').naturalWidth") > 0
    assert not browser.exceptions, browser.exceptions


def test_compliance_check_from_studio(browser, studio, tmp_path, monkeypatch):
    import campaign_compliance
    from test_campaign_render import campaign_with_logo, render_project
    monkeypatch.setattr(campaign_compliance, "_gateway",
                        lambda *a: {"results": []})                    # no real AI
    cid = campaign_with_logo()
    path, _ = render_project(tmp_path, cid)
    projects.run_project(path, action="render")
    clip = next((path / "clips").glob("*.mp4"))
    httpd = studio()
    open_production(browser, httpd.base, cid)
    browser.wait("document.querySelector('[data-check]') !== null")
    browser.evaluate("document.querySelector('[data-check]').click()")
    browser.wait("document.querySelector('.prod-report') !== null", timeout=120)
    text = browser.evaluate("document.querySelector('.prod-compliance').textContent")
    assert "Video and audio integrity" in text and "measured in the video" in text
    report = campaign_compliance.report(tmp_path / "projects", cid, path.name, clip.name)
    assert report and not report["stale"]
    logo_row = next(r for r in report["results"] if r["category"] == "editing.logo_duration")
    assert logo_row["status"] == "pass"                       # first 5 s, measured in frames
    # a re-render produces a new clip; the old report stays attached to the old file
    with open(clip, "ab") as f:
        f.write(b"\0")
    browser.evaluate("loadProduction()", await_promise=True)
    browser.wait("document.querySelector('.prod-compliance').textContent.includes('out of date')")
    assert not browser.exceptions, browser.exceptions
