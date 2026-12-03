"""Real-browser test of the Campaigns workspace (headless Edge/Chrome)."""
import json
import threading

import pytest

import campaigns
import dashboard
from browser import Browser, find_browser

pytestmark = pytest.mark.skipif(find_browser() is None, reason="no Edge/Chrome installed")
BRIEF = "SAMPLE BRIEF\r\n  Line two keeps its spaces.  \n\tTabbed line ✓\n"
# 1x1 transparent PNG
PNG_B64 = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
           "60e6kgAAAABJRU5ErkJggg==")


@pytest.fixture(scope="module")
def browser():
    b = Browser()
    yield b
    b.close()


def start(root):
    httpd = dashboard.make_server(root, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    httpd.base = f"http://127.0.0.1:{httpd.server_port}"
    httpd.thread = thread
    return httpd


def stop(httpd):
    httpd.shutdown()
    httpd.server_close()
    httpd.app.close()
    httpd.thread.join(5)


def answer_dialog(browser, value=None, ok=True):
    browser.wait("document.querySelector('#app-dialog').open")
    if value is not None:
        browser.evaluate(f"document.querySelector('#app-dialog-input').value = {json.dumps(value)}")
    browser.evaluate(f"document.querySelector('#app-dialog-{'ok' if ok else 'cancel'}').click()")
    browser.wait("!document.querySelector('#app-dialog').open")


def test_campaign_workspace_create_upload_restart_duplicate_remove(browser, tmp_path):
    httpd = start(tmp_path / "projects")
    try:
        browser.goto(httpd.base + "/", wait_for="typeof state !== 'undefined' && state.token")
        browser.evaluate("document.querySelector('#open-campaigns').click()")
        browser.wait("!document.querySelector('#campaigns-view').hidden")
        assert browser.evaluate("document.querySelector('#dashboard-view').hidden")
        browser.evaluate("document.querySelector('#campaign-new').click()")
        answer_dialog(browser, "Browser test campaign")
        browser.wait("!document.querySelector('#campaign-form').hidden")
        browser.evaluate(f"""(() => {{
          const f = document.querySelector('#campaign-form');
          f.elements.url.value = 'https://example.com/c';
          f.querySelector('[value=youtube]').checked = true;
          f.querySelector('[value=x]').checked = true;
          f.elements.brief.value = {json.dumps(BRIEF)};
          f.elements.channels.value = 'Sample Channel';
          f.elements.mentions.value = '@SampleTeam';
          f.elements.hashtags.value = '#SampleTag #Another';
          f.dispatchEvent(new Event('input', {{bubbles: true}}));
        }})()""")
        assert not browser.evaluate("document.querySelector('#campaign-dirty').hidden")
        browser.evaluate("document.querySelector('#campaign-save').click()")
        browser.wait("document.querySelector('#campaign-dirty').hidden")
        # upload a logo and a reference file through the real upload path
        browser.evaluate(f"""(async () => {{
          const bytes = Uint8Array.from(atob('{PNG_B64}'), c => c.charCodeAt(0));
          await uploadCampaignFiles([new File([bytes], 'logo.png')], 'logo');
          await uploadCampaignFiles([new File(['%PDF-1.4 test'], 'brief.pdf'),
                                     new File(['MZ'], 'bad.exe')], 'reference');
        }})()""", await_promise=True)
        browser.wait("document.querySelector('#campaign-logo img') !== null")
        browser.wait("document.querySelector('#campaign-logo img').naturalWidth === 1")
        assert "brief.pdf" in browser.evaluate("document.querySelector('#campaign-files').textContent")
        assert "not accepted" in browser.evaluate("document.querySelector('#campaign-error').textContent")
        cid = browser.evaluate("campaignState.current.id")
    finally:
        stop(httpd)

    # "restart" Studio: a new server over the same configuration folder
    httpd = start(tmp_path / "projects")
    try:
        browser.goto(httpd.base + f"/#campaigns/{cid}",
                     wait_for="typeof state !== 'undefined' && state.token")
        # the profile is complete, so the campaign opens on its next step
        browser.wait("!document.querySelector('#campaign-req').hidden")
        assert browser.evaluate("document.querySelector('#tab-profile').dataset.state") == "done"
        browser.evaluate("document.querySelector('#tab-profile').click()")
        browser.wait("!document.querySelector('#campaign-form').hidden")
        assert browser.evaluate("document.querySelector('#cf-brief').value") == BRIEF.replace("\r\n", "\n")
        saved = campaigns.load(cid)
        assert saved["brief"].replace("\r\n", "\n") == BRIEF.replace("\r\n", "\n")
        assert saved["platforms"] == ["youtube", "x"]
        assert saved["requirements"]["hashtags"] == ["#SampleTag", "#Another"]
        assert [a["name"] for a in saved["assets"]] == ["logo.png", "brief.pdf"]
        browser.wait("document.querySelector('#campaign-logo img').naturalWidth === 1")

        browser.evaluate("document.querySelector('#campaign-duplicate').click()")
        browser.wait(f"campaignState.current && campaignState.current.id !== '{cid}'")
        copy = browser.evaluate("campaignState.current.id")
        assert len(campaigns.load(copy)["assets"]) == 2
        browser.wait("document.querySelectorAll('#campaign-list [data-campaign]').length === 2")

        browser.evaluate("document.querySelector('#campaign-remove').click()")
        browser.wait("document.querySelector('#app-dialog').open")
        browser.evaluate("document.querySelector('#app-dialog-input').value = 'wrong name'")
        browser.evaluate("document.querySelector('#app-dialog-ok').click()")
        browser.wait("!document.querySelector('#app-dialog-error').hidden")   # refused
        assert browser.evaluate("document.querySelector('#app-dialog').open")
        browser.evaluate("document.querySelector('#app-dialog-cancel').click()")
        browser.wait("!document.querySelector('#app-dialog').open")
        assert campaigns.load(copy)
        browser.evaluate("document.querySelector('#campaign-remove').click()")
        answer_dialog(browser, "Browser test campaign (copy)")
        browser.wait("document.querySelectorAll('#campaign-list [data-campaign]').length === 1")
        assert [c["id"] for c in campaigns.list_campaigns()] == [cid]
        assert not browser.exceptions, browser.exceptions
    finally:
        stop(httpd)


def test_reopening_the_dialog_at_once_keeps_each_answer_separate(browser, tmp_path):
    """Regression: the shared dialog's late "close" event made the next dialog
    resolve as cancelled ("Nothing was removed.") before the user answered."""
    httpd = start(tmp_path / "projects")
    try:
        browser.goto(httpd.base + "/", wait_for="typeof state !== 'undefined' && state.token")
        result = browser.evaluate("""(async () => {
          const results = [];
          const first = askDialog({title: "First", input: {label: "x"}}).then(v => results.push(["first", v]));
          document.querySelector('#app-dialog-cancel').click();      // close (event comes later)
          const second = askDialog({title: "Second", input: {label: "y"}})
            .then(v => results.push(["second", v]));                 // reopened in the same task
          await new Promise(r => setTimeout(r, 300));                // the late close event fires
          const pending = document.querySelector('#app-dialog').open && results.length === 1;
          document.querySelector('#app-dialog-input').value = "typed";
          document.querySelector('#app-dialog-ok').click();
          await Promise.all([first, second]);
          await new Promise(r => setTimeout(r, 100));
          return JSON.stringify({pending, results});
        })()""", await_promise=True)
        data = json.loads(result)
        assert data["pending"], "the second dialog must still wait for the user"
        assert data["results"] == [["first", None], ["second", "typed"]]
        assert not browser.exceptions, browser.exceptions
    finally:
        stop(httpd)
