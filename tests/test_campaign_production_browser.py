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
