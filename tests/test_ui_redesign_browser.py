"""Real-browser tests of the Studio design system (December 2026 redesign):
breadcrumbs, one Settings section at a time with deep links, the Processing
defaults that save through the automation form, Projects search/filter/sort,
the phone bottom navigation, the tablet icon rail, distinct status colours
and clip posters. Nothing is uploaded or posted.
"""
import json
import threading
import time

import pytest

import dashboard
import projects
from browser import Browser, find_browser
from test_share import make_clip

pytestmark = pytest.mark.skipif(find_browser() is None, reason="no Edge/Chrome installed")


@pytest.fixture(scope="module")
def browser():
    b = Browser()
    # project thumbnails come from YouTube's image server: never reached in tests
    b.call("Network.setBlockedURLs", urls=["*ytimg.com*"])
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
    httpd.app.close()


def open_studio(browser, studio, hash_=""):
    browser.call("Emulation.clearDeviceMetricsOverride")
    browser.goto("about:blank")
    browser.goto(studio.base + "/" + hash_, wait_for="typeof state !== 'undefined' && state.token")
    browser.exceptions.clear()


def crumbs(browser):
    return browser.evaluate("[...document.querySelectorAll('#breadcrumb li')]"
                            ".map(l => l.textContent.trim())")


def test_breadcrumb_follows_every_view_and_leads_back(browser, studio):
    pid, path, clip = make_clip(studio.app)
    open_studio(browser, studio)
    browser.wait("!document.querySelector('#new-view').hidden")
    assert crumbs(browser) == ["Home"]
    for show, expected in (("showDashboard()", ["Home", "Projects"]),
                           ("showCampaigns()", ["Home", "Campaigns"]),
                           (f"showShare('{pid}')", ["Home", "Share & Export"])):
        browser.evaluate(show)
        browser.wait(f"{json.dumps(expected)}.join('|') === [...document.querySelectorAll"
                     "('#breadcrumb li')].map(l => l.textContent.trim()).join('|')")
    browser.evaluate(f"selectProject('{pid}')")
    browser.wait("!document.querySelector('#project-view').hidden", timeout=15)
    browser.wait("state.detail && document.querySelector('#project-title').textContent !== 'Project'",
                 timeout=15)
    title = browser.evaluate("document.querySelector('#project-title').textContent")
    browser.wait(f"[...document.querySelectorAll('#breadcrumb li')].map(l => l.textContent.trim())"
                 f".join('|') === {json.dumps('Projects|' + title)}")
    assert browser.evaluate("document.querySelector('#breadcrumb [aria-current=page]')"
                            ".textContent") == title
    browser.evaluate("document.querySelector('#breadcrumb [data-goto=dashboard]').click()")
    browser.wait("!document.querySelector('#dashboard-view').hidden")
    assert not browser.exceptions, browser.exceptions


def test_settings_show_one_section_at_a_time_with_deep_links(browser, studio):
    open_studio(browser, studio, "#settings")
    browser.wait("!document.querySelector('#settings-view').hidden")
    sections = browser.evaluate("[...document.querySelectorAll('[data-settings-section]')]"
                                ".map(s => s.id)")
    assert sections == ["settings-youtube", "settings-publishing", "settings-hosting",
                        "ai-panel", "settings-ai-usage", "settings-automation",
                        "settings-processing", "settings-brands", "storage-panel"]
    jumps = browser.evaluate("[...document.querySelectorAll('[data-settings-jump]')]"
                             ".map(b => b.dataset.settingsJump)")
    assert jumps == sections, "every section has a navigation entry"
    visible = "[...document.querySelectorAll('[data-settings-section]')].filter(s => !s.hidden).map(s => s.id)"
    assert browser.evaluate(visible) == ["settings-youtube"]
    for target in ("storage-panel", "settings-hosting", "settings-ai-usage"):
        box = browser.evaluate(f"(() => {{ const b = document.querySelector('[data-settings-jump=\"{target}\"]');"
                               " b.scrollIntoView({block: 'center'}); const r = b.getBoundingClientRect();"
                               " return {x: r.left + r.width / 2, y: r.top + r.height / 2}; })()")
        for kind in ("mousePressed", "mouseReleased"):
            browser.call("Input.dispatchMouseEvent", type=kind, x=box["x"], y=box["y"],
                         button="left", clickCount=1)
        browser.wait(f"{visible}.join() === '{target}'")
        assert browser.evaluate("location.hash") == f"#settings/{target}"
        assert browser.evaluate(f"document.querySelector('[data-settings-jump=\"{target}\"]')"
                                ".getAttribute('aria-current')") == "true"
    # a deep link opens that section directly
    open_studio(browser, studio, "#settings/settings-publishing")
    browser.wait(f"{visible}.join() === 'settings-publishing'")
    browser.wait("document.querySelectorAll('[data-pub]').length === 4", timeout=15)  # Rizamo + 3
    # the Share & Export link goes straight to the publishing accounts
    pid, path, clip = make_clip(studio.app)
    browser.evaluate(f"showShare('{pid}')")
    browser.wait("document.querySelector('#share-youtube-account [data-goto-arg]')", timeout=15)
    browser.evaluate("document.querySelector('#share-youtube-account [data-goto-arg]').click()")
    browser.wait(f"!document.querySelector('#settings-view').hidden && {visible}.join() === "
                 "'settings-publishing'")
    assert not browser.exceptions, browser.exceptions


def test_processing_defaults_save_through_the_automation_form(browser, studio):
    open_studio(browser, studio, "#settings/settings-processing")
    browser.wait("!document.querySelector('#settings-processing').hidden")
    browser.wait("state.overview && document.querySelector('#dash-settings-form')"
                 ".elements.aspect.value !== ''", timeout=15)
    form = "document.querySelector('#dash-settings-form')"
    # the fields live in the Processing section but belong to the one form
    assert browser.evaluate(f"{form}.elements.aspect.closest('#settings-processing') !== null")
    assert browser.evaluate(f"{form}.elements.resume_after_restart.closest('#settings-processing') !== null")
    browser.evaluate(f"{form}.elements.aspect.value = '16:9';"
                     f"{form}.elements.resume_after_restart.checked = false;"
                     "document.querySelector('#settings-processing button[type=submit]').click()")
    try:
        browser.wait("document.querySelector('#notice').textContent.includes('Automation settings saved')",
                     timeout=15)
    except TimeoutError:
        raise AssertionError(browser.evaluate("document.querySelector('#notice').textContent")
                             + " | " + str(browser.exceptions))
    saved = studio.app.settings.get()
    assert saved["new_project_options"]["aspect"] == "16:9"
    assert saved["resume_after_restart"] is False
    assert not browser.exceptions, browser.exceptions


def test_projects_search_filter_and_sort_in_the_page(browser, studio):
    root = studio.app.root
    made = []
    for title, status, clips in (("Alpha heist", "complete", 2), ("Bravo chase", "review", 0),
                                 ("Charlie crash", "failed", 0)):
        state = projects.create_project(root, f"https://www.youtube.com/watch?v={title[:5]}abcdef",
                                        {"min_len": 15})
        path = projects.project_path(root, state["id"])
        if clips:
            (path / "clips").mkdir()
            for i in range(clips):
                (path / "clips" / f"00{i}-clip.mp4").write_bytes(b"\0" * 64)
        projects.update_project(path, lambda s, st=status, t=title: s.update(
            status=st, source_meta={"title": t}))
        made.append(state["id"])
        time.sleep(0.05)
    open_studio(browser, studio, "#dashboard")
    browser.wait("document.querySelectorAll('#dash-rows tr').length === 3", timeout=15)
    names = "[...document.querySelectorAll('#dash-rows .dash-name')].map(b => b.textContent)"
    browser.evaluate("{ const s = document.querySelector('#dash-search'); s.value = 'chase';"
                     " s.dispatchEvent(new Event('input')); }")
    browser.wait(f"{names}.join() === 'Bravo chase'")
    assert browser.evaluate("document.querySelector('#dash-result-count').textContent") == \
        "1 of 3 shown"
    browser.evaluate("{ const s = document.querySelector('#dash-search'); s.value = 'nothing-like-this';"
                     " s.dispatchEvent(new Event('input')); }")
    browser.wait("document.querySelector('#dash-rows').textContent.includes('No projects match')")
    browser.evaluate("{ const s = document.querySelector('#dash-search'); s.value = '';"
                     " s.dispatchEvent(new Event('input'));"
                     "const f = document.querySelector('#dash-filter'); f.value = 'attention';"
                     " f.dispatchEvent(new Event('change')); }")
    browser.wait(f"{names}.join() === 'Charlie crash'")
    browser.evaluate("{ const f = document.querySelector('#dash-filter'); f.value = 'all';"
                     " f.dispatchEvent(new Event('change'));"
                     "const o = document.querySelector('#dash-sort'); o.value = 'title';"
                     " o.dispatchEvent(new Event('change')); }")
    browser.wait(f"{names}.join() === 'Alpha heist,Bravo chase,Charlie crash'")
    browser.evaluate("{ const o = document.querySelector('#dash-sort'); o.value = 'clips';"
                     " o.dispatchEvent(new Event('change')); }")
    browser.wait(f"{names}[0] === 'Alpha heist'")
    assert "2 clips" in browser.evaluate("document.querySelector('#dash-rows tr').textContent")
    # filtering never hides actions: the failed project keeps its Retry
    assert browser.evaluate("document.querySelectorAll('[data-dash-retry]').length") == 1
    assert not browser.exceptions, browser.exceptions


def test_phone_bottom_navigation_and_tablet_icon_rail(browser, studio):
    open_studio(browser, studio)
    try:
        browser.call("Emulation.setDeviceMetricsOverride", width=390, height=844,
                     deviceScaleFactor=1, mobile=True)
        browser.pump(0.5)
        boxes = browser.evaluate("[...document.querySelectorAll('[data-nav]')].map(b => {"
                                 " const r = b.getBoundingClientRect();"
                                 " return {top: r.top, bottom: r.bottom, w: r.width,"
                                 " label: b.getAttribute('aria-label') || b.textContent.trim()}; })")
        assert len(boxes) == 5
        assert all(b["bottom"] <= 844 + 1 and b["top"] >= 844 - 80 and b["w"] >= 44 for b in boxes), \
            f"the five sections sit in a bottom bar: {boxes}"
        assert [b["label"] for b in boxes] == ["Home", "Projects", "Campaigns", "Share & Export",
                                               "Settings"]
        # a real tap on the bottom bar switches view
        tab = boxes[4]
        browser.evaluate("1")
        x = browser.evaluate("(() => { const r = document.querySelector('#open-settings')"
                             ".getBoundingClientRect(); return r.left + r.width / 2; })()")
        for kind in ("mousePressed", "mouseReleased"):
            browser.call("Input.dispatchMouseEvent", type=kind, x=x, y=(tab["top"] + tab["bottom"]) / 2,
                         button="left", clickCount=1)
        browser.wait("!document.querySelector('#settings-view').hidden")
        assert browser.evaluate("document.documentElement.scrollWidth <= innerWidth")
        # tablet: icon rail, labels hidden visually but still the accessible names
        browser.call("Emulation.setDeviceMetricsOverride", width=820, height=1180,
                     deviceScaleFactor=1, mobile=False)
        browser.pump(0.5)
        rail = browser.evaluate("document.querySelector('.rail').getBoundingClientRect().width")
        assert rail <= 80
        label = browser.evaluate("(() => { const r = document.querySelector('#open-campaigns .nav-label')"
                                 ".getBoundingClientRect(); return r.width * r.height; })()")
        assert label <= 1
        assert browser.evaluate("document.querySelector('#open-campaigns').textContent.trim()") == \
            "Campaigns"
        assert browser.evaluate("document.documentElement.scrollWidth <= innerWidth")
    finally:
        browser.call("Emulation.clearDeviceMetricsOverride")
    assert not browser.exceptions, browser.exceptions


STATES = ["not_connected", "needs_configuration", "needs_approval", "ready", "uploading",
          "processing", "draft_uploaded", "awaiting_user", "published", "failed", "rate_limited",
          "needs_attention"]


def test_publishing_states_are_visually_distinguishable(browser, studio):
    open_studio(browser, studio)
    styles = browser.evaluate(f"""(() => {{
        const box = document.createElement('div'); document.querySelector('main').append(box);
        const out = {{}};
        for (const s of {json.dumps(STATES)}) {{
            const conn = ['not_connected', 'needs_configuration', 'needs_approval'].includes(s);
            box.innerHTML = shareChip(conn ? 'conn-' + s : s, s);
            const c = getComputedStyle(box.firstElementChild);
            const dot = getComputedStyle(box.firstElementChild, '::before');
            out[s] = [c.color, c.backgroundColor, c.borderStyle, c.borderColor, dot.content].join(' ');
        }}
        box.remove(); return out; }})()""")
    assert len(set(styles.values())) == len(STATES), styles
    # Published is the only filled success chip; a TikTok draft never looks published
    success = browser.evaluate("(() => { const e = document.createElement('i');"
                               " e.style.color = 'var(--success)'; document.body.append(e);"
                               " const c = getComputedStyle(e).color; e.remove(); return c; })()")
    filled = {s for s, v in styles.items() if f"{success} solid" in v}
    assert filled == {"published"}, styles
    assert styles["draft_uploaded"] != styles["published"] != styles["awaiting_user"]


def test_rendered_clips_show_their_poster_and_keep_every_action(browser, studio):
    pid, path, clip = make_clip(studio.app)
    open_studio(browser, studio)
    browser.evaluate(f"selectProject('{pid}')")
    browser.wait("document.querySelectorAll('#outputs .output-card').length === 1", timeout=15)
    card = "document.querySelector('#outputs .output-card')"
    src = browser.evaluate(f"{card}.querySelector('.output-play img').getAttribute('src')")
    assert src.endswith(clip.with_suffix(".png").name)
    assert browser.evaluate(f"{card}.querySelector('.output-play').getAttribute('aria-label')")\
        .startswith("Play in player")
    html = browser.evaluate(f"{card}.innerHTML")
    for needle in ("MP4 ↓", "data-delete-clip", "data-share-clip", "data-clip-select"):
        assert needle in html
    assert browser.evaluate("document.querySelectorAll('video').length") == 1
    assert not browser.exceptions, browser.exceptions


def test_project_thumbnails_only_for_known_youtube_videos(browser, studio):
    root = studio.app.root
    known = projects.create_project(root, "https://www.youtube.com/watch?v=dQw4w9WgXcQ", {})
    projects.update_project(projects.project_path(root, known["id"]), lambda s: s.update(
        source_meta={"title": "Known video", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}))
    unknown = projects.create_project(root, "https://www.youtube.com/watch?v=zzzzzzzzzzz", {})
    browser.requests.clear()
    open_studio(browser, studio)
    browser.wait("document.querySelectorAll('#home-recent .recent-card').length === 2", timeout=15)
    # the thumbnail was requested from YouTube's image server (blocked here)...
    browser.pump(0.5)
    wanted = [r["url"] for r in browser.api_requests("ytimg.com")]
    assert wanted and set(wanted) == {"https://i.ytimg.com/vi/dQw4w9WgXcQ/mqdefault.jpg"}, wanted
    # ...and the failed load fell back to the initial tile; the project
    # without metadata never asked for one
    browser.wait(f"!document.querySelector('[data-dash-open=\"{known['id']}\"] img')", timeout=10)
    assert browser.evaluate(f"document.querySelector('[data-dash-open=\"{known['id']}\"] "
                            ".proj-initial').textContent") == "K"
    assert browser.evaluate(f"document.querySelector('[data-dash-open=\"{unknown['id']}\"] img')") is None


@pytest.mark.parametrize("form, field", [("#brand-form", "name"), ("#caption-form", "caption-preset-name")])
def test_preset_name_patterns_are_valid_and_enforced_in_the_browser(browser, studio, form, field):
    open_studio(browser, studio)
    browser.console.clear()
    selector = f"{form} [name={field}]" if field == "name" else f"#{field}"
    results = browser.evaluate(f"""(() => {{
        const input = document.querySelector({json.dumps(selector)});
        const out = {{}};
        for (const value of ['my-channel_2', 'ABC', 'a'.repeat(60), 'bad name!', 'emoji😀', 'a'.repeat(61), 'dash-']) {{
            input.value = value; out[value] = input.validity.valid;
        }}
        return out; }})()""")
    assert results == {"my-channel_2": True, "ABC": True, "a" * 60: True, "bad name!": False,
                       "emoji😀": False, "a" * 61: False, "dash-": True}, results
    bad = [c for c in browser.console if "pattern" in (c["text"] or "").lower()]
    assert not bad, bad


def test_projects_page_uses_the_same_name_as_home_and_the_sidebar(browser, studio):
    import urllib.request
    root = studio.app.root
    state = projects.create_project(root, "https://www.youtube.com/watch?v=abcdefghijk", {})
    path = projects.project_path(root, state["id"])
    projects.update_project(path, lambda s: s.update(
        title="My renamed project", source_meta={"title": "Original source title"}))
    plain = projects.create_project(root, "https://www.youtube.com/watch?v=bcdefghijkl", {})
    projects.update_project(projects.project_path(root, plain["id"]),
                            lambda s: s.update(source_meta={"title": "Only a source title"}))
    before = (path / "project.json").read_bytes()
    # the overview keeps the source title and adds the display name
    with urllib.request.urlopen(studio.base + "/api/overview") as response:
        rows = {r["id"]: r for r in json.loads(response.read())["projects"]}
    assert rows[state["id"]]["title"] == "Original source title"
    assert rows[state["id"]]["display_title"] == "My renamed project"
    assert rows[plain["id"]]["display_title"] == "Only a source title"
    open_studio(browser, studio, "#dashboard")
    name = f"document.querySelector('#dash-rows [data-dash-open=\"{state['id']}\"]')"
    browser.wait(f"{name}?.textContent === 'My renamed project'", timeout=15)
    assert browser.evaluate(f"{name}.title") == "Source: Original source title"
    assert browser.evaluate(f"document.querySelector('#dash-rows [data-dash-open=\"{plain['id']}\"]')"
                            ".title") == "", "no tooltip when the names are the same"
    browser.evaluate("document.querySelector('[data-dash-layout=list]').click()")
    assert browser.evaluate(f"{name}.textContent") == "My renamed project"
    browser.evaluate("document.querySelector('[data-dash-layout=grid]').click()")
    # search finds the project by its name and by its source title
    for query in ("renamed", "original source"):
        browser.evaluate(f"{{ const s = document.querySelector('#dash-search'); s.value = {json.dumps(query)};"
                         " s.dispatchEvent(new Event('input')); }")
        browser.wait(f"[...document.querySelectorAll('#dash-rows .dash-name')].map(b => b.textContent)"
                     ".join() === 'My renamed project'")
    browser.evaluate("{ const s = document.querySelector('#dash-search'); s.value = '';"
                     " s.dispatchEvent(new Event('input')); }")
    # Home and the sidebar show the same name
    assert browser.evaluate(f"document.querySelector('#projects [data-id=\"{state['id']}\"] strong')"
                            ".textContent") == "My renamed project"
    assert "My renamed project" in browser.evaluate(
        f"document.querySelector('#home-recent [data-dash-open=\"{state['id']}\"]').textContent")
    # opening from Projects opens that project under the same name
    browser.evaluate(f"{name}.click()")
    browser.wait("!document.querySelector('#project-view').hidden", timeout=15)
    browser.wait("document.querySelector('#project-title').textContent === 'My renamed project'",
                 timeout=15)
    # the project menu still works from the sidebar, and nothing was written
    browser.evaluate(f"document.querySelector('[data-menu-for=\"{state['id']}\"]').click()")
    browser.wait("!document.querySelector('#project-menu').hidden")
    browser.evaluate("document.querySelector('#project-menu [data-menu=storage]').click()")
    browser.wait("document.querySelector('#app-dialog').open", timeout=10)
    browser.evaluate("document.querySelector('#app-dialog-ok').click()")
    assert (path / "project.json").read_bytes() == before, "viewing never changes project data"
    assert not browser.exceptions, browser.exceptions
