"""Real-browser tests: Campaigns as a guided Profile -> Requirements ->
Production workflow (mocked AI, headless Edge/Chrome).

A step is complete when it is saved: Profile when the saved campaign has a
name, a brief and a platform; Requirements when they are approved. A
successful save that completes a step opens the next one; nothing else moves
the user (typing, a failed save, an incomplete save, re-saving a completed
step). Opening a campaign shows its next incomplete step."""
import json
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


def open_campaign(browser, studio, cid):
    browser.goto(studio.base + f"/#campaigns/{cid}",
                 wait_for="typeof state !== 'undefined' && state.token")
    browser.wait(f"campaignState.current && campaignState.current.id === '{cid}'")
    browser.wait("!document.querySelector('#campaign-tabs').hidden")
    browser.requests.clear()
    browser.console.clear()
    browser.exceptions.clear()


def shown(browser):
    """The open step: the visible panel and the selected tab must agree."""
    panels = browser.evaluate("""[['profile', '#campaign-form'], ['requirements', '#campaign-req'],
        ['production', '#campaign-prod']].filter(([k, s]) => !document.querySelector(s).hidden)
        .map(([k]) => k)""")
    tabs = browser.evaluate("""[...document.querySelectorAll('#campaign-tabs [role=tab]')]
        .filter(t => t.getAttribute('aria-selected') === 'true').map(t => t.dataset.step)""")
    assert panels == tabs, (panels, tabs)
    return panels[0] if panels else None


def steps(browser):
    return browser.evaluate("""Object.fromEntries([...document.querySelectorAll(
        '#campaign-tabs [role=tab]')].map(t => [t.dataset.step, t.dataset.state]))""")


def wait_shown(browser, step):
    browser.wait(f"!document.querySelector('{ {'profile': '#campaign-form', 'requirements': '#campaign-req', 'production': '#campaign-prod'}[step]}').hidden", timeout=20)
    assert shown(browser) == step


def fill(browser, name, value):
    browser.evaluate(f"""(() => {{ const f = document.querySelector('#campaign-form').elements[{name!r}];
        f.value = {json.dumps(value)}; f.dispatchEvent(new Event('input', {{bubbles: true}})); }})()""")


def tick_platform(browser, platform="youtube"):
    browser.evaluate(f"""(() => {{ const b = document.querySelector('#campaign-form [name=platform][value={platform}]');
        b.checked = true; b.dispatchEvent(new Event('change', {{bubbles: true}})); }})()""")


def saves(browser, cid):
    return len(browser.api_requests(f"/api/campaigns/{cid}/save"))


def dialog_ok(browser):
    browser.wait("document.querySelector('#app-dialog').open")
    browser.evaluate("document.querySelector('#app-dialog-ok').click()")
    browser.wait("!document.querySelector('#app-dialog').open")


def no_errors(browser):
    assert not browser.exceptions, browser.exceptions
    assert not [c for c in browser.console if c["level"] == "error"], browser.console


# ------------------------------------------------------------------ Profile

def test_completing_the_profile_opens_requirements(browser, studio):
    cid = campaigns.create({"name": "New campaign"})["id"]
    open_campaign(browser, studio, cid)
    assert shown(browser) == "profile"
    assert steps(browser) == {"profile": "current", "requirements": "todo", "production": "todo"}
    fill(browser, "brief", BRIEF)
    tick_platform(browser)
    browser.pump(0.5)
    assert shown(browser) == "profile", "typing never moves the user"
    browser.evaluate("document.querySelector('#campaign-save').click()")
    wait_shown(browser, "requirements")
    assert steps(browser) == {"profile": "done", "requirements": "current", "production": "todo"}
    saved = campaigns.load(cid)
    assert saved["brief"] == BRIEF and saved["platforms"] == ["youtube"]
    assert saves(browser, cid) == 1
    assert "Requirements" in browser.evaluate("document.querySelector('#campaign-steps').textContent")
    no_errors(browser)


def test_incomplete_profile_is_saved_but_does_not_advance(browser, studio):
    cid = campaigns.create({"name": "New campaign"})["id"]
    open_campaign(browser, studio, cid)
    fill(browser, "notes", "half done")
    browser.evaluate("document.querySelector('#campaign-save').click()")
    browser.wait("document.querySelector('#campaign-dirty').hidden && "
                 "!document.querySelector('#campaign-error').hidden")
    message = browser.evaluate("document.querySelector('#campaign-error').textContent")
    assert "brief" in message and "platform" in message, message
    assert shown(browser) == "profile"
    assert steps(browser)["profile"] == "current"
    assert campaigns.load(cid)["notes"] == "half done", "nothing typed is lost"
    no_errors(browser)


def test_rejected_profile_save_stays_with_the_servers_error(browser, studio):
    cid = campaigns.create({"name": "New campaign"})["id"]
    open_campaign(browser, studio, cid)
    fill(browser, "brief", BRIEF)
    tick_platform(browser)
    fill(browser, "url", "not a web address")
    browser.evaluate("document.querySelector('#campaign-save').click()")
    browser.wait("!document.querySelector('#campaign-error').hidden")
    assert "http" in browser.evaluate("document.querySelector('#campaign-error').textContent")
    browser.pump(0.5)
    assert shown(browser) == "profile"
    assert browser.evaluate("document.querySelector('#campaign-form').elements.brief.value") == BRIEF
    assert not browser.evaluate("document.querySelector('#campaign-dirty').hidden"), \
        "the unsaved edits are kept"
    assert campaigns.load(cid)["brief"] == ""
    assert not browser.evaluate("document.querySelector('#campaign-save').disabled")


def test_failing_backend_keeps_the_profile_open(browser, studio, monkeypatch):
    cid = campaigns.create({"name": "New campaign"})["id"]
    open_campaign(browser, studio, cid)

    def broken(*args, **kwargs):
        raise campaigns.CampaignError("The campaign could not be written (disk full).")
    monkeypatch.setattr(campaigns, "update", broken)
    fill(browser, "brief", BRIEF)
    tick_platform(browser)
    browser.evaluate("document.querySelector('#campaign-save').click()")
    browser.wait("!document.querySelector('#campaign-error').hidden")
    assert "disk full" in browser.evaluate("document.querySelector('#campaign-error').textContent")
    browser.pump(0.5)
    assert shown(browser) == "profile" and steps(browser)["profile"] == "current"


def test_double_click_saves_once(browser, studio, monkeypatch):
    cid = campaigns.create({"name": "New campaign"})["id"]
    open_campaign(browser, studio, cid)
    real = campaigns.update

    def slow(*args, **kwargs):
        import time
        time.sleep(0.6)
        return real(*args, **kwargs)
    monkeypatch.setattr(campaigns, "update", slow)
    fill(browser, "brief", BRIEF)
    tick_platform(browser)
    busy = browser.evaluate("""(() => { const b = document.querySelector('#campaign-save');
        b.click(); const during = b.disabled; b.click(); b.click();
        document.querySelector('#campaign-form').requestSubmit(); return during; })()""")
    assert busy, "the button is disabled while the save runs"
    wait_shown(browser, "requirements")
    browser.pump(0.8)
    assert saves(browser, cid) == 1
    assert shown(browser) == "requirements"
    no_errors(browser)


def test_resaving_a_completed_profile_stays_on_profile(browser, studio):
    cid = campaigns.create({"name": "Done", "brief": BRIEF, "platforms": ["youtube"]})["id"]
    open_campaign(browser, studio, cid)
    wait_shown(browser, "requirements")                  # its next incomplete step
    browser.evaluate("document.querySelector('#tab-profile').click()")
    wait_shown(browser, "profile")
    assert steps(browser)["profile"] == "done"
    fill(browser, "notes", "edited later")
    browser.evaluate("document.querySelector('#campaign-save').click()")
    browser.wait("document.querySelector('#campaign-dirty').hidden")
    browser.pump(0.5)
    assert shown(browser) == "profile", "editing a completed step never redirects"
    assert campaigns.load(cid)["notes"] == "edited later"


# -------------------------------------------------------------- Requirements

def test_approving_requirements_opens_production(browser, studio):
    cid = campaigns.create({"name": "Ready", "brief": BRIEF, "platforms": ["youtube"]})["id"]
    open_campaign(browser, studio, cid)
    wait_shown(browser, "requirements")
    assert steps(browser) == {"profile": "done", "requirements": "current", "production": "todo"}
    browser.evaluate("document.querySelector('#req-analyze').click()")
    browser.wait("document.querySelector('#req-state').textContent.startsWith('Draft')", timeout=30)
    assert shown(browser) == "requirements", "analysing is not completing"
    browser.evaluate("document.querySelector('#req-save').hidden || document.querySelector('#req-save').click()")
    browser.pump(0.5)
    assert shown(browser) == "requirements", "a draft is not approved requirements"
    browser.evaluate("document.querySelector('#req-approve').click()")
    dialog_ok(browser)
    wait_shown(browser, "production")
    assert steps(browser) == {"profile": "done", "requirements": "done", "production": "current"}
    assert cr.approved_requirements(cid)["state"] == "approved"
    assert len(browser.api_requests(f"/api/campaigns/{cid}/requirements/approve")) == 1
    no_errors(browser)


def test_requirements_with_an_open_conflict_do_not_advance(browser, studio):
    brief = BRIEF + "Clips must be no longer than 45 seconds.\n"        # contradicts 60 s
    cid = campaigns.create({"name": "Conflict", "brief": brief, "platforms": ["youtube"]})["id"]
    open_campaign(browser, studio, cid)
    wait_shown(browser, "requirements")
    browser.evaluate("document.querySelector('#req-analyze').click()")
    browser.wait("document.querySelector('#req-state').textContent.startsWith('Draft')", timeout=30)
    browser.evaluate("document.querySelector('#req-approve').click()")
    browser.wait("!document.querySelector('#req-error').hidden")
    assert "conflict" in browser.evaluate("document.querySelector('#req-error').textContent")
    browser.pump(0.5)
    assert shown(browser) == "requirements" and steps(browser)["requirements"] == "current"
    assert cr.approved_requirements(cid) is None, "nothing was approved"


# ---------------------------------------------------- existing campaigns, tabs

def approved(name="Approved"):
    cid = campaigns.create({"name": name, "brief": BRIEF, "platforms": ["youtube"],
                            "notes": "keep me"})["id"]
    cr.approve(cid, cr.analyze(cid, generate=FakeAI())["revision"])
    return cid


def test_existing_campaign_with_a_complete_profile_opens_requirements(browser, studio):
    cid = campaigns.create({"name": "Half", "brief": BRIEF, "platforms": ["tiktok"]})["id"]
    open_campaign(browser, studio, cid)
    wait_shown(browser, "requirements")
    assert steps(browser) == {"profile": "done", "requirements": "current", "production": "todo"}


def test_existing_complete_campaign_opens_production_and_tabs_still_work(browser, studio):
    cid = approved()
    before = campaigns.load(cid)
    open_campaign(browser, studio, cid)
    wait_shown(browser, "production")
    assert steps(browser) == {"profile": "done", "requirements": "done", "production": "current"}
    browser.evaluate("document.querySelector('#tab-profile').click()")
    wait_shown(browser, "profile")
    form = browser.evaluate("""(() => { const f = document.querySelector('#campaign-form').elements;
        return [f.name.value, f.brief.value, f.notes.value]; })()""")
    assert form == ["Approved", BRIEF, "keep me"], "saved data is shown unchanged"
    browser.evaluate("document.querySelector('#tab-requirements').click()")
    wait_shown(browser, "requirements")
    browser.wait("document.querySelector('#req-state').textContent.startsWith('Approved')")
    browser.evaluate("document.querySelector('#tab-production').click()")
    wait_shown(browser, "production")
    assert steps(browser)["production"] == "current" and steps(browser)["profile"] == "done"
    assert campaigns.load(cid) == before, "navigating never changes the campaign"
    no_errors(browser)


def test_new_campaign_from_the_dialog_starts_on_profile(browser, studio):
    open_campaign(browser, studio, approved("Other"))
    browser.evaluate("document.querySelector('#campaign-new').click()")
    browser.wait("document.querySelector('#app-dialog').open")
    browser.evaluate("""(() => { const i = document.querySelector('#app-dialog input');
        i.value = 'Fresh'; i.dispatchEvent(new Event('input', {bubbles: true})); })()""")
    browser.evaluate("document.querySelector('#app-dialog-ok').click()")
    browser.wait("campaignState.current && campaignState.current.name === 'Fresh'")
    wait_shown(browser, "profile")
    assert steps(browser) == {"profile": "current", "requirements": "todo", "production": "todo"}
