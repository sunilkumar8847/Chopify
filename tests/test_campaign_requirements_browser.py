"""Real-browser test: Analyze -> Review -> Approve (mocked AI, headless Edge/Chrome)."""
import threading

import pytest

import campaign_requirements as cr
import campaigns
import dashboard
from browser import Browser, find_browser
from test_campaign_requirements import BRIEF, FakeAI

pytestmark = pytest.mark.skipif(find_browser() is None, reason="no Edge/Chrome installed")


@pytest.fixture(scope="module")
def browser():
    b = Browser()
    yield b
    b.close()


@pytest.fixture
def studio(tmp_path, monkeypatch):
    monkeypatch.setattr(cr, "gateway_generate", FakeAI())
    httpd = dashboard.make_server(tmp_path / "projects", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    httpd.base = f"http://127.0.0.1:{httpd.server_port}"
    yield httpd
    httpd.shutdown()
    httpd.server_close()
    httpd.app.close()
    thread.join(5)


def dialog_ok(browser):
    browser.wait("document.querySelector('#app-dialog').open")
    browser.evaluate("document.querySelector('#app-dialog-ok').click()")
    browser.wait("!document.querySelector('#app-dialog').open")


def text(browser, selector):
    return browser.evaluate(f"document.querySelector({selector!r}).textContent")


def test_analyze_review_and_approve_in_studio(browser, studio):
    brief = BRIEF + "Clips must be no longer than 45 seconds.\n"        # contradicts 60 s
    cid = campaigns.create({"name": "UI campaign", "brief": brief, "platforms": ["youtube"]})["id"]
    browser.goto(studio.base + f"/#campaigns/{cid}",
                 wait_for="typeof state !== 'undefined' && state.token")
    browser.wait("!document.querySelector('#campaign-tabs').hidden")
    browser.evaluate("document.querySelector('#tab-requirements').click()")
    browser.wait("!document.querySelector('#campaign-req').hidden")
    browser.wait("document.querySelector('#req-state').textContent === 'Not analyzed'")
    assert browser.evaluate("document.querySelector('#campaign-form').hidden")

    browser.evaluate("document.querySelector('#req-analyze').click()")
    browser.wait("document.querySelector('#req-state').textContent.startsWith('Draft')")
    assert "1 open conflict" in text(browser, "#req-counts")
    assert text(browser, "#req-route") == cr.route_label()             # the configured route
    assert "Unspecified" in text(browser, "#req-body")                  # e.g. logo position
    assert browser.evaluate("document.querySelectorAll('.req-section').length") == 5
    # expand a requirement and check its exact quotation
    browser.evaluate("""(() => { const r = [...document.querySelectorAll('.req-item')]
        .find(x => x.textContent.includes('strong hook')); r.open = true; })()""")
    assert browser.evaluate("""[...document.querySelectorAll('.req-item[open] blockquote')]
        .some(b => b.textContent === 'Clips must start with a strong hook in the first 3 seconds.')""")
    # edit the hook value
    browser.evaluate("""(() => { const r = document.querySelector('.req-item[open]');
        const f = r.querySelector('[data-field=value]'); f.value = 'hook within 2 s';
        f.dispatchEvent(new Event('input', {bubbles: true})); })()""")
    assert not browser.evaluate("document.querySelector('#req-dirty').hidden")
    # approval is refused while the conflict is open
    browser.evaluate("document.querySelector('#req-approve').click()")
    browser.wait("!document.querySelector('#req-error').hidden")
    assert "conflict" in text(browser, "#req-error")
    # resolve: keep the 60-second limit
    browser.evaluate("""(() => { const b = [...document.querySelectorAll('[data-keep]')]
        .find(x => x.closest('li').textContent.includes('60 seconds')); b.click(); })()""")
    browser.wait("document.querySelector('#req-counts').textContent.includes('0 open conflict')")
    browser.evaluate("document.querySelector('#req-save').click()")
    browser.wait("document.querySelector('#req-dirty').hidden")
    draft = cr.state(cid)["draft"]
    hook = next(r for r in draft["requirements"] if r["category"] == "discovery.hook")
    assert hook["value"] == "hook within 2 s" and hook["edited"]
    assert [r["value"] for r in draft["requirements"]
            if r["category"] == "discovery.max_duration"] == [60]
    # approve
    browser.evaluate("document.querySelector('#req-approve').click()")
    dialog_ok(browser)
    browser.wait("document.querySelector('#req-state').textContent.startsWith('Approved')")
    assert cr.approved_requirements(cid)["state"] == "approved"
    assert not browser.evaluate("document.querySelector('#req-edit-approved').hidden")
    assert browser.evaluate("document.querySelector('#req-approve').hidden")   # read-only view
    assert campaigns.load(cid)["brief"] == brief
    assert not browser.exceptions, browser.exceptions
