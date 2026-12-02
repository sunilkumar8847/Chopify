"""Real-browser tests of the redesigned Studio: navigation, progressive
disclosure, Clip Studio's next step, the Share & Export center and layouts
from phone to desktop.

Clicks are real mouse events at the element's position (CDP Input), so a
control that is covered, off-screen or hidden fails the test. Nothing is
uploaded: YouTube only gets a draft in the local upload queue.
"""
import json
import threading

import pytest

import dashboard
import projects
from browser import Browser, find_browser
from test_share import TEXT, make_clip

pytestmark = pytest.mark.skipif(find_browser() is None, reason="no Edge/Chrome installed")


@pytest.fixture(scope="module")
def browser():
    b = Browser()
    yield b
    b.close()


@pytest.fixture
def studio(tmp_path):
    httpd = dashboard.make_server(tmp_path / "projects", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    httpd.base = f"http://127.0.0.1:{httpd.server_port}"
    yield httpd
    httpd.shutdown()
    httpd.server_close()
    httpd.app.close()      # stop background timers and workers before the next test


def open_studio(browser, studio, hash_=""):
    browser.call("Emulation.clearDeviceMetricsOverride")
    browser.goto(studio.base + "/" + hash_, wait_for="typeof state !== 'undefined' && state.token")
    browser.exceptions.clear()


def click(browser, selector):
    """A real mouse click in the middle of the element (it must be visible
    and on top there)."""
    box = browser.evaluate(
        f"(() => {{ const el = document.querySelector({json.dumps(selector)});"
        " if (!el) return null; el.scrollIntoView({block: 'center'});"
        " const r = el.getBoundingClientRect();"
        " const x = r.left + r.width / 2, y = r.top + r.height / 2;"
        " const top = document.elementFromPoint(x, y);"
        " return {x, y, w: r.width, h: r.height, hit: !!top && (top === el || el.contains(top))}; })()")
    assert box, f"{selector} not found"
    assert box["w"] > 0 and box["h"] > 0 and box["hit"], f"{selector} is not clickable: {box}"
    for kind in ("mousePressed", "mouseReleased"):
        browser.call("Input.dispatchMouseEvent", type=kind, x=box["x"], y=box["y"],
                     button="left", clickCount=1)


def visible(browser, selector):
    return browser.evaluate(
        f"(() => {{ const el = document.querySelector({json.dumps(selector)});"
        " return !!el && el.checkVisibility() && el.getClientRects().length > 0; })()")


def notice(browser):
    return browser.evaluate("document.querySelector('#notice').textContent")


NAV = {"#open-home": ("#new-view", "home"), "#open-dashboard": ("#dashboard-view", "dashboard"),
       "#open-campaigns": ("#campaigns-view", "campaigns"),
       "#open-share": ("#share-view", "share"), "#open-settings": ("#settings-view", "settings")}
VIEWS = ["#new-view", "#project-view", "#dashboard-view", "#campaigns-view", "#share-view",
         "#settings-view"]


def test_every_main_section_is_one_click_away(browser, studio):
    open_studio(browser, studio)
    browser.wait("!document.querySelector('#new-view').hidden")
    for button, (view, nav) in list(NAV.items()) + [("#open-home", NAV["#open-home"])]:
        click(browser, button)
        browser.wait(f"!document.querySelector('{view}').hidden")
        shown = browser.evaluate(
            f"{json.dumps(VIEWS)}.filter(v => !document.querySelector(v).hidden)")
        assert shown == [view], f"{button} shows exactly one view"
        assert browser.evaluate(
            f"document.querySelector('{button}').getAttribute('aria-current')") == "page"
        assert browser.evaluate("document.querySelectorAll('[data-nav][aria-current]').length") == 1
    assert not browser.exceptions, browser.exceptions


@pytest.mark.parametrize("hash_,view", [("#dashboard", "#dashboard-view"),
                                        ("#projects", "#dashboard-view"),
                                        ("#campaigns", "#campaigns-view"),
                                        ("#share", "#share-view"),
                                        ("#settings", "#settings-view")])
def test_links_into_each_section_still_work(browser, studio, hash_, view):
    open_studio(browser, studio, hash_)
    browser.wait(f"!document.querySelector('{view}').hidden")


# Every existing feature, where it lives after the redesign. The panel must be
# in that view and its main control must exist (most are reachable directly;
# "advanced" ones sit in a collapsed section that one click opens).
PARITY = {
    "#new-view": ["#create-form", "#sources", "#detect", "#new-aspect", "#new-profile",
                  "#new-device", "#new-subtitles", "#new-model", "#new-style",
                  "#detect-record-start", "#live-form", "#live-sessions", "#discover-form",
                  "#discover-popular", "#discover-watch", "#dash-channel-form",
                  "#dash-check-now", "#home-recent"],
    "#dashboard-view": ["#dash-cards", "#dash-rows", "#dash-uploads", "#dash-jobs",
                        "#dash-events", "#dash-pause-processing", "#dash-pause-uploads",
                        "#dash-refresh"],
    "#campaigns-view": ["#campaign-new", "#campaign-list", "#campaign-form", "#campaign-req",
                        "#campaign-prod", "#tab-requirements", "#tab-production",
                        "#req-analyze", "#prod-add-video"],
    "#share-view": ["#share-project", "#share-clips", "#share-destinations",
                    "#share-text-form", "#share-prepare", "#share-publish",
                    "#share-platform-settings", "#share-results", "#share-history"],
    "#settings-view": ["#yt-status", "#yt-client-form", "#yt-connect", "#yt-disconnect",
                       "#yt-settings-form", "#ai-mode-form", "#ai-providers", "#ai-usage-rows",
                       "#dash-settings-form", "#brand-form", "#storage-cards",
                       "#storage-rows", "#storage-refresh", "#storage-clean-all",
                       "#publishing-accounts", "#hosting-form"],
    "#project-view": ["#prepare", "#cancel-job", "#candidates", "#select-all", "#select-none",
                      "#save-candidates", "#preview", "#render", "#show-transcript",
                      "#show-captions", "#transcript-words", "#save-transcript",
                      "#caption-presets", "#caption-preview", "#caption-form",
                      "#save-caption-preset", "#settings-form", "#stream-settings",
                      "#facecam-detect", "#facecam-mark", "#facecam-clear", "#layout-preview",
                      "#search-mode", "#query", "#brand-select", "#recording-panel",
                      "#record-start", "#record-stop", "#record-finalize", "#outputs",
                      "#autopublish-open", "#delete-selected-clips", "#delete-all-clips",
                      "#log", "#project-actions", "#discovery-details", "#next-step",
                      "#share-project-open"],
}
FORM_FIELDS = ["clip_mode", "aspect", "min_len", "max_len", "layout", "style", "brand_name",
               "highlights", "max_clips", "center1", "center2", "embed_model", "profile",
               "subtitles", "whisper_model", "device", "llm", "min_score", "preferred_len",
               "framing", "duration_mode", "hinglish_ai", "tighten", "loudnorm",
               "split_ratio", "gameplay_framing", "gameplay_x", "facecam_region"]


def test_feature_parity_every_control_has_a_home(browser, studio):
    open_studio(browser, studio)
    for view, selectors in PARITY.items():
        missing = browser.evaluate(
            f"{json.dumps(selectors)}.filter(s => !document.querySelector('{view}')"
            ".querySelector(s))")
        assert missing == [], f"missing from {view}: {missing}"
    fields = browser.evaluate(
        f"{json.dumps(FORM_FIELDS)}.filter(n => !document.querySelector('#settings-form')"
        ".elements.namedItem(n))")
    assert fields == [], f"settings fields lost: {fields}"
    for dialog in ("#publish-dialog", "#delete-dialog", "#app-dialog", "#consent-dialog",
                   "#publish-review"):
        assert browser.evaluate(f"!!document.querySelector('{dialog}')")
    menu = browser.evaluate("[...document.querySelectorAll('#project-menu [data-menu]')]"
                            ".map(b => b.dataset.menu)")
    assert menu == ["rename", "open-folder", "storage", "delete"]


def test_basic_settings_first_advanced_collapsed_but_saved(browser, studio):
    pid, path, clip = make_clip(studio.app)
    projects.atomic_json(path / "segments.json", [])
    open_studio(browser, studio)
    browser.evaluate(f"selectProject('{pid}')")
    browser.wait("!document.querySelector('#project-view').hidden", timeout=15)
    for name in ("clip_mode", "aspect", "min_len", "max_len", "layout", "style"):
        assert visible(browser, f"#settings-form [name={name}]"), f"{name} is basic"
    assert browser.evaluate("document.querySelector('#advanced-settings').open") is False
    assert not visible(browser, "#settings-form [name=min_score]")
    assert not browser.evaluate("document.querySelector('.caption-details').open")
    click(browser, "#advanced-settings > summary")
    browser.wait("document.querySelector('#advanced-settings').open")
    assert visible(browser, "#settings-form [name=min_score]")
    browser.evaluate("(() => { const f = document.querySelector('#settings-form');"
                     " f.elements.min_score.value = '6.5'; f.elements.max_len.value = '100'; })()")
    click(browser, "#settings-form button[type=submit]")
    browser.wait("document.querySelector('#notice').textContent.includes('Settings saved')")
    options = projects.read_project(path)["options"]
    assert options["min_score"] == 6.5 and options["max_len"] == 100


def test_create_form_shows_basics_and_keeps_advanced_options(browser, studio):
    open_studio(browser, studio)
    assert visible(browser, "#sources") and visible(browser, "#new-aspect")
    assert not visible(browser, "#new-profile"), "advanced options start collapsed"
    click(browser, "#create-advanced > summary")
    browser.wait("document.querySelector('#create-advanced').open")
    for sel in ("#new-profile", "#new-device", "#new-subtitles", "#new-model", "#new-style"):
        assert visible(browser, sel)
    assert browser.evaluate("document.querySelectorAll('.flow-steps li').length") == 8


def test_clip_studio_points_to_the_next_step_and_into_sharing(browser, studio):
    pid, path, clip = make_clip(studio.app)
    projects.atomic_json(path / "segments.json", [
        {"start": 10.0, "end": 105.1, "hook": "Bank heist", "overall": 8}])
    projects.update_project(path, lambda s: s.update(status="complete", stage="complete"))
    open_studio(browser, studio)
    browser.evaluate(f"selectProject('{pid}')")
    browser.wait("!document.querySelector('#next-step').hidden", timeout=15)
    assert "ready to share" in browser.evaluate("document.querySelector('#next-step-title')"
                                                ".textContent")
    steps = browser.evaluate("[...document.querySelectorAll('#project-steps li')]"
                             ".map(l => l.className)")
    assert steps[:5] == ["done"] * 5 and steps[5] == "current"
    assert visible(browser, "#share-project-open")
    click(browser, f'[data-share-clip="{clip.name}"]')
    browser.wait("!document.querySelector('#share-view').hidden")
    browser.wait(f"shareState.clip === {json.dumps(clip.name)}")
    browser.wait("document.querySelector('#share-text-form').elements.title.value !== ''")
    assert browser.evaluate("location.hash") == f"#share/{pid}"


def _open_share(browser, studio, pid):
    open_studio(browser, studio, f"#share/{pid}")
    browser.wait("document.querySelectorAll('[data-share-dest]').length === 4", timeout=15)
    browser.wait("document.querySelectorAll('.share-result').length === 4", timeout=15)


def test_share_center_offers_four_destinations_with_clear_modes(browser, studio):
    pid, path, clip = make_clip(studio.app)
    _open_share(browser, studio, pid)
    cards = browser.evaluate("[...document.querySelectorAll('[data-share-dest]')].map(b => "
                             "({p: b.dataset.shareDest, text: b.textContent,"
                             " pressed: b.getAttribute('aria-pressed'),"
                             " icon: !!b.querySelector('svg')}))")
    assert [c["p"] for c in cards] == ["youtube", "instagram", "tiktok", "x"]
    assert all(c["pressed"] == "false" and c["icon"] for c in cards)
    # nothing is connected: every card says so and why, none claims it can publish
    assert all("Needs configuration" in c["text"] or "Not connected" in c["text"]
               for c in cards)
    assert "Settings" in cards[0]["text"] and "App ID" in cards[1]["text"]
    assert "client key" in cards[2]["text"] and "client ID" in cards[3]["text"]
    assert browser.evaluate("document.querySelector('#share-prepare').disabled") is True
    assert browser.evaluate("document.querySelector('#share-publish').disabled") is True
    assert browser.evaluate("[...document.querySelectorAll('.share-result')]"
                            ".every(r => r.textContent.includes('Not published or prepared yet'))")
    click(browser, '[data-share-dest="x"]')
    browser.wait("document.querySelector('#share-summary').textContent.includes('not ready to publish')")
    assert browser.evaluate("document.querySelector('#share-publish').disabled") is True, \
        "a platform that is not connected cannot be published to"
    assert browser.evaluate("document.querySelector('#share-prepare').disabled") is False, \
        "it can still get a manual export package"


@pytest.mark.parametrize("chosen", [["instagram"], ["tiktok"], ["x"],
                                    ["instagram", "tiktok", "x"]])
def test_manual_destinations_prepare_packages_never_published(browser, studio, chosen):
    pid, path, clip = make_clip(studio.app)
    _open_share(browser, studio, pid)
    for platform in chosen:
        click(browser, f'[data-share-dest="{platform}"]')
        browser.wait(f"document.querySelector('[data-share-dest=\"{platform}\"]')"
                     ".getAttribute('aria-pressed') === 'true'")
    label = browser.evaluate("document.querySelector('#share-prepare').textContent")
    assert label == (f"Export packages ({len(chosen)})" if len(chosen) > 1
                     else "Export package (1)")
    click(browser, "#share-prepare")
    browser.wait("document.querySelector('#notice').textContent.includes('Nothing was posted')",
                 timeout=20)
    for platform in chosen:
        browser.wait(f"document.querySelector('[data-result=\"{platform}\"] .pkg-block .share-chip')"
                     "?.textContent === 'Ready to upload'")
        assert (path / "share" / clip.stem / platform / "post.json").is_file()
        text = browser.evaluate(f"document.querySelector('[data-result=\"{platform}\"]')"
                                ".textContent")
        assert "Manual export package" in text and "not a published post" in text
        assert "Published" not in text
        for link in ("Video ↓", "Metadata ↓", "Instructions ↓", "Cover ↓"):
            assert link in text
    untouched = [p for p in ("instagram", "tiktok", "x") if p not in chosen]
    for platform in untouched:
        assert not (path / "share" / clip.stem / platform).exists()
    assert studio.app.uploads.entries() == [] and studio.app.publisher.queue.jobs() == []
    assert not browser.exceptions, browser.exceptions
    href = browser.evaluate(f"document.querySelector('[data-result=\"{chosen[0]}\"] "
                            "a[href$=\"post.json\"]').href")
    meta = browser.evaluate(f"fetch({json.dumps(href)}).then(r => r.json())", await_promise=True)
    assert meta["published"] is False and meta["video"] == str(clip)


def test_publish_to_three_platforms_after_review_with_confirmed_results(browser, studio,
                                                                        monkeypatch):
    # The fake platforms stand in for Instagram, TikTok, X and the storage
    # bucket; the browser goes through Settings-saved apps, the review dialog
    # and the background worker exactly as a user would.
    from publishing import transport
    from test_publishing import FakeSocial, configure_all, connect
    social = FakeSocial()
    social.ig_status = ["FINISHED"]
    social.tt_status = ["SEND_TO_USER_INBOX"]
    social.x_processing = ["succeeded"]
    monkeypatch.setattr(transport, "default", social)
    pub = studio.app.publisher
    configure_all(pub)
    for platform in ("instagram", "tiktok", "x"):
        connect(pub, platform)
    pid, path, clip = make_clip(studio.app)
    _open_share(browser, studio, pid)
    for platform in ("youtube", "instagram", "tiktok", "x"):
        click(browser, f'[data-share-dest="{platform}"]')
    browser.wait("document.querySelectorAll('[data-platform-settings]').length === 4")
    assert "@gtaclips" in browser.evaluate("document.querySelector('[data-share-dest=x]').textContent")
    assert browser.evaluate("document.querySelector('#share-publish').textContent") == \
        "Publish to 3…", "YouTube is not connected, so it is left out"
    click(browser, "#share-publish")
    browser.wait("document.querySelector('#publish-review').open", timeout=15)
    review = browser.evaluate("document.querySelector('#publish-review-body').textContent")
    assert "Instagram" in review and "TikTok" in review and "X" in review
    assert "Draft to your TikTok inbox" in review and "$0.015" in review
    assert social.count("/media", "POST") == 0 and pub.queue.jobs() == [], \
        "nothing is sent before the confirmation"
    click(browser, "#publish-review-go")
    browser.wait("document.querySelector('#notice').textContent.includes('started')", timeout=15)
    pub.kick()
    for platform, label in (("instagram", "Published"), ("x", "Published"),
                            ("tiktok", "Draft uploaded to TikTok, awaiting user completion")):
        browser.wait(f"document.querySelector('[data-result=\"{platform}\"] .job-block .share-chip')"
                     f"?.textContent === {json.dumps(label)}", timeout=40)
    ig = browser.evaluate("document.querySelector('[data-result=instagram] .job-block').textContent")
    assert "Open post" in ig and "ID M-1" in ig
    assert browser.evaluate("document.querySelector('[data-result=x] .job-block a').href") == \
        "https://x.com/gtaclips/status/1900000000000000001"
    assert "Published" not in browser.evaluate(
        "document.querySelector('[data-result=tiktok]').textContent")
    assert social.count("/2/tweets") == 1 and social.count("/media_publish") == 1
    assert studio.app.uploads.entries() == [], "YouTube was not connected: nothing queued"
    assert not browser.exceptions, browser.exceptions


def test_settings_lists_publishing_accounts_without_revealing_secrets(browser, studio):
    studio.app.publisher.configure("x", {"client_id": "x-client-id",
                                         "client_secret": "x-client-secret-123"})
    open_studio(browser, studio, "#settings")
    browser.wait("document.querySelectorAll('[data-pub]').length === 3", timeout=15)
    text = browser.evaluate("document.querySelector('#settings-publishing').innerHTML")
    assert "x-client-secret-123" not in text and "••••-123" in text
    assert "/oauth/x/callback" in text and "Needs configuration" in text
    assert browser.evaluate("document.querySelector('#hosting-form [name=endpoint]') !== null")


def test_one_destination_failing_shows_its_error_and_keeps_the_rest(browser, studio,
                                                                    monkeypatch):
    import share
    pid, path, clip = make_clip(studio.app)
    real = share.package
    monkeypatch.setattr(share, "package", lambda p, c, platform, t: (
        (_ for _ in ()).throw(OSError("disk full")) if platform == "x" else real(p, c, platform, t)))
    _open_share(browser, studio, pid)
    for platform in ("instagram", "x"):
        click(browser, f'[data-share-dest="{platform}"]')
    click(browser, "#share-prepare")
    browser.wait("document.querySelector('#notice').textContent.includes('1 of 2 packages prepared')",
                 timeout=20)
    browser.wait("document.querySelector('[data-result=\"x\"] .pkg-block .share-chip')"
                 "?.textContent === 'Failed'")
    assert "disk full" in browser.evaluate("document.querySelector('[data-result=\"x\"]')"
                                           ".textContent")
    assert browser.evaluate("document.querySelector('[data-result=\"instagram\"] .pkg-block "
                            ".share-chip').textContent") == "Ready to upload"


def test_youtube_published_only_with_a_confirmed_upload(browser, studio):
    pid, path, clip = make_clip(studio.app)
    studio.app.share_prepare(pid, clip.name, ["youtube"], TEXT)
    entry = studio.app.uploads.entries()[0]
    studio.app.uploads._save([{**entry, "state": "uploaded",
                               "url": "https://youtube.com/shorts/v1"}])
    _open_share(browser, studio, pid)
    result = "document.querySelector('[data-result=\"youtube\"]')"
    assert browser.evaluate(f"{result}.querySelector('.share-chip').textContent") == "Published"
    assert browser.evaluate(f"{result}.querySelector('a').href") == "https://youtube.com/shorts/v1"


@pytest.mark.parametrize("width,height", [(390, 844), (820, 1180), (1366, 768)])
def test_views_fit_phone_tablet_and_laptop_without_sideways_scrolling(browser, studio,
                                                                      width, height):
    pid, path, clip = make_clip(studio.app)
    studio.app.share_prepare(pid, clip.name, ["instagram", "x"], TEXT)
    open_studio(browser, studio)
    browser.call("Emulation.setDeviceMetricsOverride", width=width, height=height,
                 deviceScaleFactor=1, mobile=width < 700)
    try:
        for show in ("showHome()", "showDashboard()", "showCampaigns()",
                     f"showShare('{pid}')", "showSettings()", f"selectProject('{pid}')"):
            browser.evaluate(show)
            browser.pump(0.6)
            browser.wait("document.readyState === 'complete'")
            if "Share" in show:
                browser.wait("document.querySelectorAll('.share-result').length === 4")
                browser.evaluate("document.querySelector('[data-share-dest=x]').click()")
            if "selectProject" in show:
                browser.wait("!document.querySelector('#project-view').hidden")
                browser.evaluate("document.querySelector('#advanced-settings').open = true")
            overflow = browser.evaluate(
                "document.documentElement.scrollWidth - document.documentElement.clientWidth")
            assert overflow <= 1, f"{show} scrolls sideways by {overflow}px at {width}px"
        # dialogs fit the screen too
        browser.evaluate("document.querySelector('#app-dialog').showModal()")
        box = browser.evaluate("(() => { const r = document.querySelector('#app-dialog')"
                               ".getBoundingClientRect(); return [r.left, r.right]; })()")
        assert box[0] >= 0 and box[1] <= width
        browser.evaluate("document.querySelector('#app-dialog').close()")
        nav = browser.evaluate("[...document.querySelectorAll('[data-nav]')].map(b => "
                               "b.getBoundingClientRect().height > 0)")
        assert all(nav), "every navigation item is on screen or scrollable into view"
    finally:
        browser.call("Emulation.clearDeviceMetricsOverride")
    assert not browser.exceptions, browser.exceptions


def test_no_console_errors_walking_through_every_view(browser, studio):
    pid, path, clip = make_clip(studio.app)
    open_studio(browser, studio)
    browser.console.clear()
    for show in ("showDashboard()", "showCampaigns()", f"showShare('{pid}')",
                 "showSettings()", f"selectProject('{pid}')", "showHome()"):
        browser.evaluate(show)
        browser.pump(0.8)
    errors = [c for c in browser.console if c["level"] == "error"
              and "favicon" not in (c["text"] or "")]
    assert not errors and not browser.exceptions, (errors, browser.exceptions)
