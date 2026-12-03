"""Real-browser tests of the shared Studio player (headless Edge/Chrome).

Regression for "a 9:16 Short is zoomed in": the video box was sized from its
width (height: 100% did not resolve inside the 16:9 stage), so a portrait
clip became taller than the stage and the stage's overflow cut off its top
and bottom. Every clip must show its whole frame, centred, with its own
proportions, inside the viewport - only the display changes, never a file."""
import hashlib
import subprocess
import threading

import pytest

import dashboard
import projects
from browser import Browser, find_browser

pytestmark = pytest.mark.skipif(find_browser() is None, reason="no Edge/Chrome installed")
URL = "https://youtu.be/CukYTtF72KY"
SIZES = {"portrait": (360, 640), "landscape": (640, 360), "square": (480, 480)}
VIEWPORTS = [(1920, 1080), (1366, 768), (1024, 768), (768, 1024), (430, 932), (390, 844)]

# The drawn picture of the video (object-fit applied) and where it sits.
MEASURE = """(() => {
  const v = document.querySelector('#source-player');
  const stage = v.closest('.player-wrap');
  const r = v.getBoundingClientRect(), s = stage.getBoundingClientRect();
  const fit = getComputedStyle(v).objectFit, vw = v.videoWidth, vh = v.videoHeight;
  let w = r.width, h = r.height;
  if (fit === 'contain' || fit === 'scale-down') { const k = Math.min(r.width / vw, r.height / vh); w = vw * k; h = vh * k; }
  if (fit === 'cover') { const k = Math.max(r.width / vw, r.height / vh); w = vw * k; h = vh * k; }
  const left = r.left + (r.width - w) / 2, top = r.top + (r.height - h) / 2;
  return {natural: [vw, vh], fit, picture: {left, top, right: left + w, bottom: top + h, w, h},
          box: {left: r.left, top: r.top, right: r.right, bottom: r.bottom},
          stage: {left: s.left, top: s.top, right: s.right, bottom: s.bottom, w: s.width, h: s.height},
          viewport: [innerWidth, innerHeight], playsinline: v.playsInline, controls: v.controls,
          background: getComputedStyle(stage).backgroundColor};
})()"""


def _clip(path, size):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                    f"testsrc2=size={size[0]}x{size[1]}:rate=25:duration=3",
                    "-pix_fmt", "yuv420p", str(path)], check=True)


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def studio(tmp_path_factory):
    root = tmp_path_factory.mktemp("player") / "projects"
    state = projects.create_project(root, URL, {"min_len": 15})
    path = projects.project_path(root, state["id"])
    (path / "clips").mkdir()
    for i, (kind, size) in enumerate(SIZES.items(), 1):
        _clip(path / "clips" / f"00{i}-ab1{i}-{kind}.mp4", size)
    projects.update_project(path, lambda s: s.update(status="complete"))
    httpd = dashboard.make_server(root, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    httpd.base = f"http://127.0.0.1:{httpd.server_port}"
    httpd.project = path
    httpd.digests = {p.name: _digest(p) for p in (path / "clips").glob("*.mp4")}
    yield httpd
    httpd.shutdown()
    httpd.server_close()
    httpd.app.close()
    thread.join(5)


def open_clip(browser, studio, kind):
    browser.evaluate(f"document.querySelector('#outputs [data-load-file*=\"{kind}\"]').click()")
    browser.wait("document.querySelector('#source-player').videoWidth > 0 && "
                 f"document.querySelector('#source-player').src.includes('{kind}')", timeout=20)
    browser.evaluate("document.querySelector('#source-player').pause();"
                     "document.querySelector('.player-wrap').scrollIntoView({block: 'start'})")
    browser.pump(0.3)
    return browser.evaluate(MEASURE)


def check_display(m, kind, label):
    pic, stage, box = m["picture"], m["stage"], m["box"]
    nw, nh = SIZES[kind]
    assert m["natural"] == [nw, nh], label
    assert abs(pic["w"] / pic["h"] - nw / nh) < 0.01, f"{label}: proportions kept"
    # the whole frame is visible: the drawn picture lies inside the element
    # and the element inside the stage (whose overflow would cut it off)
    for edge in ("left", "top"):
        assert pic[edge] >= box[edge] - 1 and box[edge] >= stage[edge] - 1.5, (label, edge, m)
    for edge in ("right", "bottom"):
        assert pic[edge] <= box[edge] + 1 and box[edge] <= stage[edge] + 1.5, (label, edge, m)
    # centred in the stage
    assert abs((pic["left"] + pic["right"]) / 2 - (stage["left"] + stage["right"]) / 2) <= 2, label
    assert abs((pic["top"] + pic["bottom"]) / 2 - (stage["top"] + stage["bottom"]) / 2) <= 2, label
    # never taller or wider than the viewport
    assert stage["h"] <= m["viewport"][1] and stage["w"] <= m["viewport"][0], (label, m)
    assert pic["h"] >= 0.3 * min(stage["h"], m["viewport"][1]), f"{label}: not shrunk to a stamp"
    assert m["background"] in ("rgb(7, 9, 13)",), f"{label}: dark stage around the picture"


@pytest.mark.parametrize("width, height", VIEWPORTS)
def test_every_clip_shape_is_shown_whole_centred_and_in_proportion(studio, width, height):
    browser = Browser(width=width, height=height)
    try:
        browser.call("Emulation.setDeviceMetricsOverride", width=width, height=height,
                     deviceScaleFactor=1, mobile=width < 800)
        browser.goto(studio.base + "/", wait_for="typeof state !== 'undefined' && state.token")
        browser.evaluate(f"selectProject('{studio.project.name}')", await_promise=True)
        browser.wait("document.querySelectorAll('#outputs [data-load-file]').length === 3",
                     timeout=20)
        for kind in SIZES:
            check_display(open_clip(browser, studio, kind), kind, f"{width}px {kind}")
        if width == 1366:
            # a 16:9 clip fills the stage width (no needless letterboxing)
            m = open_clip(browser, studio, "landscape")
            assert m["picture"]["w"] >= m["box"]["right"] - m["box"]["left"] - 3, m
            # a 9:16 clip uses the stage height, like a Short
            m = open_clip(browser, studio, "portrait")
            assert m["picture"]["h"] >= m["box"]["bottom"] - m["box"]["top"] - 3, m
            assert m["stage"]["h"] > 0.6 * height, "a Short is shown at a useful size"
        assert not browser.exceptions, browser.exceptions
        assert not [c for c in browser.console if c["level"] == "error"], browser.console
    finally:
        browser.close()


def test_play_stays_inline_and_the_native_controls_work(studio):
    browser = Browser(width=390, height=844)
    try:
        browser.call("Emulation.setDeviceMetricsOverride", width=390, height=844,
                     deviceScaleFactor=1, mobile=True)
        browser.goto(studio.base + "/", wait_for="typeof state !== 'undefined' && state.token")
        browser.evaluate(f"selectProject('{studio.project.name}')", await_promise=True)
        browser.wait("document.querySelectorAll('#outputs [data-load-file]').length === 3",
                     timeout=20)
        m = open_clip(browser, studio, "portrait")
        assert m["controls"] and m["playsinline"], m
        assert browser.evaluate(
            "document.querySelector('#source-player').hasAttribute('playsinline')")
        result = browser.evaluate("""(async () => {
            const v = document.querySelector('#source-player');
            v.muted = true; v.currentTime = 0; await v.play();
            await new Promise(r => setTimeout(r, 400));
            const playing = !v.paused && v.currentTime > 0;
            v.playbackRate = 1.5; v.volume = 0.4;
            v.currentTime = 2; await new Promise(r => v.addEventListener('seeked', r, {once: true}));
            v.pause();
            return {playing, fullscreen: !!document.fullscreenElement, rate: v.playbackRate,
                    volume: v.volume, time: v.currentTime};
        })()""", await_promise=True)
        assert result["playing"] and not result["fullscreen"], result
        assert result["rate"] == 1.5 and abs(result["volume"] - 0.4) < 1e-6, result
        assert abs(result["time"] - 2) < 0.2, result
        assert not browser.exceptions, browser.exceptions
    finally:
        browser.close()


def test_clip_thumbnails_show_the_whole_frame(studio):
    browser = Browser(width=1366, height=768)
    try:
        browser.goto(studio.base + "/", wait_for="typeof state !== 'undefined' && state.token")
        browser.evaluate(f"selectProject('{studio.project.name}')", await_promise=True)
        browser.wait("document.querySelectorAll('#outputs [data-load-file]').length === 3",
                     timeout=20)
        fits = browser.evaluate("""(() => {
            const probe = (cls, parent) => { const p = document.createElement(parent);
              p.className = cls.split(' ')[0]; const i = document.createElement('img');
              if (cls.includes(' ')) { const inner = document.createElement('div');
                inner.className = cls.split(' ')[1]; inner.appendChild(i); p.appendChild(inner); }
              else p.appendChild(i);
              document.body.appendChild(p); const f = getComputedStyle(i).objectFit; p.remove(); return f; };
            return {studio: probe('output-play', 'button'), production: probe('prod-clip prod-clip-head', 'div'),
                    share: probe('share-clip', 'div')};
        })()""")
        assert fits == {"studio": "contain", "production": "contain", "share": "contain"}, fits
    finally:
        browser.close()


def test_playing_never_changes_the_clip_files(studio):
    after = {p.name: _digest(p) for p in (studio.project / "clips").glob("*.mp4")}
    assert after == studio.digests
