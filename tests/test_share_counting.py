"""Platform text counters of Share & Export (share.py and the Studio page).

X: docs.x.com/fundamentals/counting-characters and twitter-text config v3
(NFC; ranges 0-4351, 8192-8205, 8208-8223, 8242-8247 weigh 1, everything
else 2; every emoji 2 however it is composed; links 23).
TikTok: the Direct Post caption limit is 2,200 UTF-16 units.
Instagram: 2,200 characters, 30 hashtags, 20 @mentions; the unit is not
defined, so Chopify counts UTF-16 units (never fewer than characters).
"""
import json
import shutil
import threading

import pytest

import dashboard
import projects
import share
import storage
from browser import Browser, find_browser
from test_share import TEXT, make_clip

# (text, X weighted length)
X_CASES = [
    ("Hello, world! 👋", 16),                         # the docs' parseTweet example
    ("a" * 280, 280),
    ("👾", 2),
    ("🙋🏽", 2),                                       # skin-tone modifier
    ("👨‍🎤", 2),                                 # ZWJ sequence
    ("👨‍👩‍👧‍👦", 2),                 # family: 4 emoji + 3 ZWJ
    ("❤️", 2),                                         # with variation selector
    ("🇮🇳", 2),                                        # flag (regional indicators)
    ("#️⃣", 2),                                         # keycap
    ("café", 4),
    ("café", 4),                                  # NFC: same as composed
    ("你好", 4),                                        # CJK weighs 2
    ("こんにちは", 10),
    ("नमस्ते", 6),                                      # Devanagari: 1 per code point
    ("வணக்கம்", 7),                                     # Tamil
    ("ਸਤ ਸ੍ਰੀ ਅਕਾਲ", 12),                                # Gurmukhi
    ("আমি", 3),                                         # Bengali
    ("https://example.com", 23),
    ("see https://example.com/a/very/long/path", 4 + 23),
    ("http://x.co", 23),
    ("visit chopify.dev now", 6 + 23 + 4),              # bare domain: at least 23
    ("a.co", 23),
    ("“quoted” — dash…", 17),                           # U+2026 is outside the 1-ranges
    ("¡Hola! ¿Qué tal? © ®", 20),
    ("€100 & <tags> @user #tag", 25),                  # U+20AC € weighs 2
    ("tab\tnew\nline", 12),
    ("", 0),
]


@pytest.mark.parametrize("text,expected", X_CASES)
def test_x_weighted_length(text, expected):
    assert share.x_length(text) == expected


def test_x_limit_is_280_weighted_for_standard_accounts():
    spec = share.PLATFORMS["x"]
    assert spec["text_max"] == 280
    assert any("standard accounts" in r and "X Premium" in r and "not assumed" in r
               for r in spec["rules"])
    title = "a" * 270
    over = {"title": title, "caption": "", "hashtags": ["gta6"]}   # 270 + 2 + 5 = 277
    assert share.checks("x", over, {}) == []
    longer = {**over, "hashtags": ["gta6", "heist"]}               # 277 + 7 = 284
    [warning] = share.checks("x", longer, {})
    assert "284 of 280" in warning and "standard accounts" in warning
    emoji = {"title": "👨‍👩‍👧‍👦" * 140, "caption": "", "hashtags": []}
    assert share.checks("x", emoji, {}) == [], "140 family emoji = 280"


def test_tiktok_counts_utf16_units():
    assert share.utf16_length("a") == 1 and share.utf16_length("😀") == 2
    assert share.utf16_length("नमस्ते") == 6 and share.utf16_length("👨‍👩‍👧‍👦") == 11
    text = {"title": "😀" * 1100, "caption": "", "hashtags": []}        # 2,200 units
    assert share.checks("tiktok", text, {}) == []
    text["title"] += "a"
    [warning] = share.checks("tiktok", text, {})
    assert "2201" in warning and "2200" in warning


def test_instagram_caption_and_hashtags():
    ok = {"title": "a" * 2190, "caption": "", "hashtags": ["gta"]}     # 2190 + 2 + 4
    assert share.checks("instagram", ok, {}) == []
    emoji = {"title": "😀" * 1100, "caption": "", "hashtags": []}
    assert share.checks("instagram", emoji, {}) == [], "counted conservatively: 2,200"
    emoji["title"] += "😀"
    assert "2202" in share.checks("instagram", emoji, {})[0]
    tags = {"title": "t", "caption": "", "hashtags": [f"tag{i}" for i in range(30)]}
    assert share.checks("instagram", tags, {}) == []
    tags["hashtags"].append("one_more")
    assert any("30 hashtags" in w for w in share.checks("instagram", tags, {}))
    mentions = {"title": " ".join(f"@user{i}" for i in range(21)), "caption": "", "hashtags": []}
    assert any("20 @mentions" in w for w in share.checks("instagram", mentions, {}))


def test_hashtags_are_found_and_cleaned_like_the_platforms():
    found = share.hashtags_in("#gta abc#no #नमस्ते, (#ok) ##x C# &#39; #tag2!")
    assert found == ["#gta", "#नमस्ते", "#ok", "#tag2"]
    assert share.clean_hashtag("#नमस्ते!") == "नमस्ते", "Indic vowel signs are kept"
    assert share.clean_hashtag("#வணக்கம்") == "வணக்கம்"
    assert share.clean_hashtag("#gta-6 heist!") == "gta6heist"


def test_post_text_policy_covers_hashtags():
    fallback = {"title": "t", "caption": "", "hashtags": [], "source": "rules"}
    with pytest.raises(ValueError, match="Roman letters"):
        share.clean_text({"title": "t", "caption": "", "hashtags": ["नमस्ते"]}, fallback)
    tamil = share.clean_text({"title": "t", "caption": "", "hashtags": ["வணக்கம்"]}, fallback)
    assert tamil["hashtags"] == ["வணக்கம்"]


# --------------------------------------------- history: restart and cleanup

def test_share_history_survives_a_restart(tmp_path):
    root = tmp_path / "projects"
    first = dashboard.make_server(root, port=0)
    pid, path, clip = make_clip(first.app)
    first.app.share_prepare(pid, clip.name, ["instagram", "x"], TEXT)
    first.server_close()
    second = dashboard.make_server(root, port=0)
    try:
        history = second.app.share_overview()["history"]
        assert {(i["platform"], i["status"]) for i in history} == {("instagram", "ready"),
                                                                   ("x", "ready")}
        status = second.app.share_project(pid)["clips"][0]["destinations"]
        assert status["instagram"]["status"] == "ready" and status["tiktok"]["status"] == \
            "not_prepared"
    finally:
        second.server_close()


def test_storage_cleanup_keeps_history_and_status_shows_removed_packages(tmp_path):
    app = dashboard.make_server(tmp_path / "projects", port=0)
    try:
        pid, path, clip = make_clip(app.app)
        (path / "audio.webm").write_bytes(b"\0" * 4096)
        app.app.share_prepare(pid, clip.name, ["instagram", "tiktok"], TEXT)
        projects.update_project(path, lambda st: st.update(status="complete"))
        entries =[{"id": "e1", "project_id": pid, "file": str(clip), "name": clip.name,
                    "state": "uploaded", "video_id": "vid1", "youtube_status": "processed",
                    "url": "https://youtube.com/shorts/vid1"}]
        plan = storage.plan(path, projects.read_project(path), entries,
                            probe=lambda p: (1080, 1920, 95.0))
        assert plan["eligible"], plan.get("reasons")
        storage.run_cleanup(path, plan)
        assert (path / "share" / "share.json").is_file(), "history is kept"
        assert clip.is_file(), "final clip is kept"
        assert not (path / "share" / clip.stem / "instagram" / "caption.txt").exists()
        status = app.app.share_project(pid)["clips"][0]["destinations"]
        assert status["instagram"]["status"] == "not_prepared"
        assert "storage cleanup" in status["instagram"]["note"]
        # preparing again restores it
        app.app.share_prepare(pid, clip.name, ["instagram"], TEXT)
        assert app.app.share_project(pid)["clips"][0]["destinations"]["instagram"][
            "status"] == "ready"
    finally:
        app.server_close()


# ------------------------------------------- the page counts the same way

@pytest.mark.skipif(find_browser() is None, reason="no Edge/Chrome installed")
def test_studio_page_counts_exactly_like_share_py(tmp_path):
    httpd = dashboard.make_server(tmp_path / "projects", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    browser = Browser()
    try:
        browser.goto(f"http://127.0.0.1:{httpd.server_port}/",
                     wait_for="typeof xLength === 'function' && state.token")
        texts = [t for t, _ in X_CASES] + [
            "#gta abc#no #नमस्ते, (#ok) ##x C# &#39; #tag2!", "😀" * 3 + "नमस्ते #टैग"]
        page = browser.evaluate(
            f"{json.dumps(texts)}.map(t => [xLength(t), utf16Length(t), hashtagsIn(t)])")
        python = [[share.x_length(t), share.utf16_length(t), share.hashtags_in(t)]
                  for t in texts]
        assert page == python
        assert not browser.exceptions
    finally:
        browser.close()
        httpd.shutdown()
