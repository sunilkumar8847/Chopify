"""End-to-end campaign workflow through the real Studio UI (headless Edge/Chrome).

Campaign -> requirements -> link video -> campaign discovery -> render with
branding -> compliance (fix + rerender) -> publish metadata -> YouTube upload
-> submission tracking -> Studio restart -> everything still there.

Real: Studio HTTP server and UI, campaign/requirements/production modules,
project pipeline, FFmpeg rendering, compliance measurements (ffprobe, frame
comparison, OCR), the YouTube account and upload queue code.
SIMULATED: Whisper (transcript), the AI (requirement extraction, story judge,
compliance AI) and Google (FakeGoogle: OAuth + resumable upload server).
"""
import base64
import json
import threading

import pytest

import campaign_compliance
import campaign_publish
import campaign_requirements as cr
import campaigns
import dashboard
import projects
import story
from browser import Browser, find_browser
from test_campaign_discovery import fit
from test_campaign_render import LOGO_COLOR, logo_png, make_video, probe
from test_campaign_requirements import FakeAI
from test_story import FakeJudge, talk
from test_youtube import CLIENT, Clock, FakeGoogle, sign_in
from youtube_auth import YouTubeAccount
from youtube_upload import UploadQueue

pytestmark = pytest.mark.skipif(find_browser() is None, reason="no Edge/Chrome installed")
BRIEF = """Clips must show a clutch round win.
Clips must be vertical 9:16 video.
The logo must stay visible for the whole clip.
Clips must be at least 10 seconds long.
Clips must be no longer than 45 seconds.
Use the hashtags #SampleTag in every post.
Mention @SampleTeam in every post.
Posts must stay up for at least 30 days.
"""


@pytest.fixture(scope="module")
def browser():
    b = Browser()
    yield b
    b.close()


def test_complete_campaign_workflow_survives_a_restart(browser, tmp_path, monkeypatch):
    # ---- simulated external services
    monkeypatch.setattr(cr, "gateway_generate", FakeAI())
    monkeypatch.setattr(campaign_compliance, "_gateway", lambda *a: {"results": []})
    words = talk(60)

    def whisper(video_path, workdir, *a, **k):
        projects.atomic_json(workdir / "transcript.json", {
            "video": str(video_path), "duration": 60.0, "words": words, "segments": []})
    monkeypatch.setattr(projects.dt, "transcribe", whisper)
    judge = FakeJudge(lambda first: [fit(first + 1, first + 3, campaign_score=9,
                                         matched=("C1",), evidence=[first + 2],
                                         title="Clutch round win")] if first == 0 else [])
    monkeypatch.setattr(story, "available", lambda options: judge)

    def in_process(self, folder, action, preview, pick, on_child=None):
        projects.run_project(folder, action=action, preview=preview, pick=pick)
        return 0
    monkeypatch.setattr(dashboard.Studio, "_run", in_process)
    clock = Clock()
    google = FakeGoogle(clock)
    client = tmp_path / "client_secret_test.json"
    client.write_text(json.dumps(CLIENT))
    account = YouTubeAccount(tmp_path / "ytconfig", http=google, clock=clock)
    account.import_client(client)
    sign_in(account, google)
    video = make_video(tmp_path / "match.mp4", seconds=60)

    def start():
        httpd = dashboard.make_server(tmp_path / "projects", port=0)
        httpd.app.youtube = account                       # the simulated Google account
        httpd.app.uploads = UploadQueue(account, clock=clock, sleep=lambda s: None,
                                        chunk_size=1 << 20)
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

    def click(selector):
        # wait until the control exists and is enabled (busy projects disable buttons)
        browser.wait(f"(() => {{ const el = document.querySelector({json.dumps(selector)});"
                     " return el && !el.disabled; })()", timeout=60)
        browser.evaluate(f"document.querySelector({json.dumps(selector)}).click()")

    def dialog_ok(value=None):
        browser.wait("document.querySelector('#app-dialog').open")
        if value is not None:
            browser.evaluate(f"document.querySelector('#app-dialog-input').value = {json.dumps(value)}")
        click("#app-dialog-ok")
        browser.wait("!document.querySelector('#app-dialog').open")

    httpd = start()
    try:
        # 1-2. open Studio, create a campaign with its brief and logo
        browser.goto(httpd.base + "/", wait_for="typeof state !== 'undefined' && state.token")
        click("#open-campaigns")
        click("#campaign-new")
        dialog_ok("E2E campaign")
        browser.wait("!document.querySelector('#campaign-form').hidden")
        browser.evaluate(f"""(() => {{ const f = document.querySelector('#campaign-form');
            f.elements.brief.value = {json.dumps(BRIEF)};
            f.elements.url.value = 'https://example.com/campaign/submit';
            f.querySelector('[value=youtube]').checked = true;
            f.dispatchEvent(new Event('input', {{bubbles: true}})); }})()""")
        click("#campaign-save")
        browser.wait("document.querySelector('#campaign-dirty').hidden")
        logo = base64.b64encode(logo_png()).decode()
        browser.evaluate(f"""(async () => {{
            const bytes = Uint8Array.from(atob('{logo}'), c => c.charCodeAt(0));
            await uploadCampaignFiles([new File([bytes], 'logo.png')], 'logo'); }})()""",
                         await_promise=True)
        cid = browser.evaluate("campaignState.current.id")
        assert campaigns.load(cid)["logo"]

        # 3. requirements: analyse and approve
        click("#tab-requirements")
        browser.wait("document.querySelector('#req-state').textContent === 'Not analyzed'")
        click("#req-analyze")
        browser.wait("document.querySelector('#req-state').textContent.startsWith('Draft')")
        click("#req-approve")
        dialog_ok()
        browser.wait("document.querySelector('#req-state').textContent.startsWith('Approved')")

        # 4-6. production: add the video, campaign-aware discovery, review
        click("#tab-production")
        browser.wait("document.querySelector('#prod-source').textContent.startsWith('Approved')")
        browser.evaluate(f"document.querySelector('#prod-source-input').value = {json.dumps(str(video))}")
        click("#prod-add-video")
        # the new project opens in Clip Studio (by the id the server returned);
        # once discovery is done, back to the campaign's Production tab
        browser.wait("!document.querySelector('#project-view').hidden && state.id", timeout=30)
        added = browser.evaluate("state.id")
        browser.wait("state.detail && state.detail.project.status === 'review'", timeout=120)
        click("#open-campaigns")
        browser.wait(f"campaignState.current && campaignState.current.id === '{cid}'")
        click("#tab-production")
        browser.wait("document.querySelector('.prod-cand') !== null", timeout=120)
        assert browser.evaluate("prodState.data.projects[0].id") == added
        assert "Clutch round win" in browser.evaluate("document.querySelector('.prod-cands').textContent")
        project_id = browser.evaluate("prodState.data.projects[0].id")
        assert "CAMPAIGN: E2E campaign" in judge.calls[0]

        # 7-9. edit & brand (deliberately wrong logo timing), render
        browser.wait("document.querySelector('#prod-settings-form') !== null")
        browser.evaluate("""(() => { const f = document.querySelector('#prod-settings-form');
            f.elements['logo.timing'].value = 'start'; f.elements['logo.seconds'].value = '2';
            f.dispatchEvent(new Event('input', {bubbles: true})); })()""")
        click("#prod-settings-save")
        browser.wait("document.querySelector('#notice').textContent.includes('Edit settings saved')")
        browser.evaluate(f"document.querySelector('[data-cands=\"{project_id}\"]').open = true")
        click(f'[data-pick="{project_id}"][value="1"]')
        click(f'[data-render="{project_id}"]')
        try:
            browser.wait("document.querySelectorAll('.prod-clip').length === 1", timeout=180)
        except TimeoutError:
            state = projects.read_project(projects.project_path(tmp_path / "projects", project_id))
            raise AssertionError({"error": browser.evaluate("document.querySelector('#prod-error').textContent"),
                                  "status": state.get("status"), "stage": state.get("stage"),
                                  "project_error": state.get("error"),
                                  "selected": browser.evaluate("JSON.stringify([...(prodState.selected[" + json.dumps(project_id) + "] || [])])")})
        clip_dir = projects.project_path(tmp_path / "projects", project_id) / "clips"
        first_clip = next(clip_dir.glob("*.mp4"))
        assert (probe(first_clip)["width"], probe(first_clip)["height"]) == (1080, 1920)

        # 10-11. compliance: the logo-timing problem is found
        click("[data-check]")
        browser.wait("document.querySelector('.prod-report') !== null", timeout=120)
        report = campaign_compliance.report(tmp_path / "projects", cid, project_id, first_clip.name)
        logo_row = next(r for r in report["results"] if r["category"] == "editing.logo_duration")
        assert logo_row["status"] == "needs_fix" and "whole clip" in logo_row["fix"]
        assert next(r for r in report["results"]
                    if r["category"] == "publication.hashtags")["status"] == "unable_to_verify"

        # 12-13. fix the setting, render again (new file; the first one is kept)
        browser.evaluate("""(() => { const f = document.querySelector('#prod-settings-form');
            f.elements['logo.timing'].value = 'whole';
            f.dispatchEvent(new Event('input', {bubbles: true})); })()""")
        click("#prod-settings-save")
        browser.wait("document.querySelector('#notice').textContent.includes('Edit settings saved')")
        browser.evaluate(f"document.querySelector('[data-cands=\"{project_id}\"]').open = true")
        click(f'[data-pick="{project_id}"][value="1"]')
        click(f'[data-render="{project_id}"]')
        browser.wait("document.querySelectorAll('.prod-clip').length === 2", timeout=180)
        assert first_clip.is_file()
        new_clip = next(c for c in clip_dir.glob("*.mp4") if c != first_clip)
        new_key = f"{project_id}/{new_clip.name}"

        # 14. publishing metadata from the campaign
        click(f'[data-pub-prepare="{new_key}"]')
        browser.wait(f"document.querySelector('[data-pub=\"{new_key}\"]') !== null")
        description = browser.evaluate(
            f"document.querySelector('[data-pub=\"{new_key}\"] [data-meta=description]').value")
        assert "@SampleTeam" in description and "#SampleTag" in description
        # check the fixed clip: logo and hashtags now pass
        click(f'[data-check="{new_key}"]')
        browser.wait(f"campaignState.current && prodState.data.projects[0].clips.find(c => c.name === {json.dumps(new_clip.name)}).compliance.report !== null", timeout=120)
        browser.wait(f"!prodState.data.projects[0].clips.find(c => c.name === {json.dumps(new_clip.name)}).compliance.job || prodState.data.projects[0].clips.find(c => c.name === {json.dumps(new_clip.name)}).compliance.job.status !== 'running'", timeout=120)
        fixed = campaign_compliance.report(tmp_path / "projects", cid, project_id, new_clip.name)
        statuses = {r["category"]: r["status"] for r in fixed["results"]}
        assert statuses["editing.logo_duration"] == "pass"
        assert statuses["publication.hashtags"] == "pass" and statuses["publication.mentions"] == "pass"
        assert statuses["publication.availability"] == "manual_check"
        assert fixed["counts"]["needs_fix"] == 0

        # 15-16. publish to YouTube (simulated Google), URL and time stored
        click(f'[data-pub-youtube="{new_key}"]')
        dialog_ok()
        browser.wait(f"document.querySelector('[data-pub=\"{new_key}\"]').textContent.includes('Published on YouTube')", timeout=60)
        record = campaign_publish.entries(cid)[new_key]
        upload = record["publications"][0]
        assert upload["mode"] == "api" and upload["url"].startswith("https://www.youtube.com/shorts/")
        assert upload["published_at"] and len(google.inserts) == 1

        # 17. submission and external review (entered by the user)
        click(f'[data-pub-submitted="{new_key}"]')
        dialog_ok()
        browser.wait(f"document.querySelector('[data-review=\"{new_key}\"]') !== null")
        browser.evaluate(f"document.querySelector('[data-review=\"{new_key}\"]').value = 'accepted'")
        click(f'[data-pub-review="{new_key}"]')
        browser.wait("document.querySelector('#prod-history').textContent.includes('Accepted')")
        assert not browser.exceptions, browser.exceptions
    finally:
        stop(httpd)

    # 18-19. restart Studio: everything is still there
    httpd = start()
    try:
        browser.goto(httpd.base + f"/#campaigns/{cid}",
                     wait_for="typeof state !== 'undefined' && state.token")
        browser.wait("!document.querySelector('#campaign-tabs').hidden")
        click("#tab-production")
        browser.wait("document.querySelectorAll('.prod-clip').length === 2", timeout=30)
        history = browser.evaluate("document.querySelector('#prod-history').textContent")
        assert "Accepted" in history and "Submitted to the campaign" in history
        assert cr.approved_requirements(cid)["state"] == "approved"
        assert campaign_compliance.report(tmp_path / "projects", cid, project_id,
                                          new_clip.name)["stale"] is False
        assert campaign_publish.entries(cid)[new_key]["publications"][0]["url"] == upload["url"]
        assert first_clip.is_file() and new_clip.is_file() and video.is_file()
        assert "Clutch round win" in browser.evaluate("document.querySelector('.prod-cands').textContent")
        assert not browser.exceptions, browser.exceptions
    finally:
        stop(httpd)
    assert LOGO_COLOR
