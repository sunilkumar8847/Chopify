"""Phase 10: campaign profiles and their assets (module and Studio routes)."""
import io
import json
import os
import struct
import subprocess
import threading
import urllib.error
import urllib.request
import zlib
from pathlib import Path

import pytest

import campaigns

BRIEF = ("SAMPLE BRIEF (test data)\r\n\r\n  Clip only the permitted streams.\n"
         "Mention @SampleTeam and use #SampleTag.\n\tKeep the logo visible.  \n"
         "Unicode: é ✓ 🎮 — keep exactly as pasted.\n")


def png(width=4, height=3, alpha=True):
    """A real, tiny PNG (RGBA when alpha)."""
    color_type, bpp = (6, 4) if alpha else (2, 3)
    raw = b"".join(b"\x00" + bytes([0, 128, 255, 0][:bpp]) * width for _ in range(height))

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64


def fields(**extra):
    base = {"name": "Sample campaign", "url": "https://example.com/campaign",
            "platforms": ["youtube", "tiktok"], "brief": BRIEF,
            "sources": {"urls": ["https://www.youtube.com/@samplechannel"],
                        "channels": ["Sample Channel"]},
            "requirements": {"mentions": ["@SampleTeam"], "hashtags": ["#SampleTag"],
                             "caption_template": "{title} @SampleTeam #SampleTag"},
            "notes": "Test notes"}
    base.update(extra)
    return base


def add(campaign_id, name, data, role="reference"):
    return campaigns.add_asset(campaign_id, name, io.BytesIO(data), len(data), role=role)


# ------------------------------------------------------------------ storage

def test_storage_is_in_the_config_folder_not_the_repository():
    repo = Path(campaigns.__file__).resolve().parent
    root = campaigns.root().resolve()
    assert root == (Path(os.environ["CHOPIFY_CONFIG"]) / "campaigns").resolve()
    assert repo not in root.parents and root != repo


def test_create_keeps_the_brief_exactly_and_has_a_stable_id():
    data = campaigns.create(fields())
    assert campaigns.ID_RE.match(data["id"])
    again = campaigns.load(data["id"])
    assert again["brief"] == BRIEF                      # byte-for-byte, incl. \r\n and spaces
    assert again["schema"] == campaigns.SCHEMA_VERSION
    assert again["structured"] is None                  # reserved for later phases
    assert again["platforms"] == ["youtube", "tiktok"]
    raw = (campaigns.root() / data["id"] / "campaign.json").read_text(encoding="utf-8")
    assert json.loads(raw)["brief"] == BRIEF
    saved = campaigns.update(data["id"], fields(name="Renamed"), data["revision"])
    assert saved["id"] == data["id"] and saved["created"] == data["created"]
    assert saved["brief"] == BRIEF


@pytest.mark.parametrize("bad, message", [
    ({"name": "  "}, "name"),
    ({"url": "javascript:alert(1)"}, "http"),
    ({"platforms": ["myspace"]}, "Platforms"),
    ({"sources": {"urls": ["ftp://x"]}}, "http"),
    ({"requirements": {"hashtags": ["#ok", "not ok!"]}}, "Hashtags"),
    ({"brief": "x" * (campaigns.LIMITS["brief"] + 1)}, "too long"),
])
def test_invalid_fields_are_refused(bad, message):
    with pytest.raises(campaigns.CampaignError, match=message):
        campaigns.create(fields(**bad))
    assert campaigns.list_campaigns() == []


def test_profiles_are_independent_and_survive_a_reload():
    a = campaigns.create(fields(name="Campaign A"))
    b = campaigns.create(fields(name="Campaign B", brief="Another brief"))
    add(a["id"], "logo.png", png(), role="logo")
    campaigns.update(b["id"], fields(name="Campaign B2", brief="Changed"), b["revision"])
    a2, b2 = campaigns.load(a["id"]), campaigns.load(b["id"])
    assert a2["name"] == "Campaign A" and a2["brief"] == BRIEF and len(a2["assets"]) == 1
    assert b2["name"] == "Campaign B2" and b2["brief"] == "Changed" and b2["assets"] == []
    assert {c["name"] for c in campaigns.list_campaigns()} == {"Campaign A", "Campaign B2"}
    # a fresh interpreter (a Studio restart) sees the same data
    out = subprocess.run(
        [os.sys.executable, "-c", "import campaigns, json; print(json.dumps("
         "[(c['name'], c['assets']) for c in campaigns.list_campaigns()]))"],
        cwd=Path(campaigns.__file__).parent, capture_output=True, text=True, check=True,
        env=os.environ)
    assert sorted(json.loads(out.stdout)) == [["Campaign A", 1], ["Campaign B2", 0]]


def test_a_stale_save_never_overwrites_newer_changes():
    data = campaigns.create(fields())
    campaigns.update(data["id"], fields(notes="first tab"), data["revision"])
    with pytest.raises(campaigns.Conflict):
        campaigns.update(data["id"], fields(notes="second tab"), data["revision"])
    assert campaigns.load(data["id"])["notes"] == "first tab"


# ------------------------------------------------------------------- assets

def test_logo_and_reference_files_are_stored_as_copies(tmp_path):
    data = campaigns.create(fields())
    original = tmp_path / "team logo.png"
    original.write_bytes(png())
    with original.open("rb") as stream:
        data, logo = campaigns.add_asset(data["id"], original.name, stream,
                                         original.stat().st_size, role="logo")
    assert data["logo"] == logo["id"]
    assert logo["transparent"] is True and (logo["width"], logo["height"]) == (4, 3)
    data, pdf = add(data["id"], "brief.pdf", PDF)
    data, video = add(data["id"], "example.mp4", MP4)
    data, jpg_less = add(data["id"], "flat.png", png(alpha=False))
    assert jpg_less["transparent"] is False
    assert [a["kind"] for a in data["assets"]] == ["image", "pdf", "video", "image"]
    for asset in data["assets"]:
        path, record = campaigns.asset_path(data["id"], asset["id"])
        assert path.parent == campaigns.root() / data["id"] / "assets"
        assert record["size"] == path.stat().st_size
    # removing Chopify's copy never touches the original
    campaigns.remove_asset(data["id"], logo["id"], confirm=True)
    assert original.read_bytes() == png()
    assert campaigns.load(data["id"])["logo"] is None


@pytest.mark.parametrize("name, data, role, message", [
    ("script.exe", b"MZ" + b"\0" * 10, "reference", "not accepted"),
    ("page.html", b"<html>", "reference", "not accepted"),
    ("vector.svg", b"<svg/>", "logo", "not accepted"),
    ("fake.png", b"not a png at all", "logo", "does not look like"),
    ("fake.pdf", b"hello", "reference", "does not look like"),
    ("brief.pdf", PDF, "logo", "must be an image"),
    ("empty.png", b"", "logo", "empty"),
])
def test_bad_files_are_refused(name, data, role, message):
    campaign = campaigns.create(fields())
    with pytest.raises(campaigns.CampaignError, match=message):
        add(campaign["id"], name, data, role)
    assert campaigns.load(campaign["id"])["assets"] == []
    assert not list((campaigns.root() / campaign["id"]).glob("assets/*"))


def test_size_limits_are_enforced(monkeypatch):
    campaign = campaigns.create(fields())
    monkeypatch.setattr(campaigns, "LOGO_MAX", 50)
    with pytest.raises(campaigns.CampaignError, match="limit"):
        add(campaign["id"], "logo.png", png(width=40, height=40), role="logo")
    assert not list((campaigns.root() / campaign["id"]).glob("assets/*"))


def test_an_interrupted_upload_leaves_nothing_behind():
    campaign = campaigns.create(fields())
    data = PDF
    with pytest.raises(campaigns.CampaignError, match="stopped"):
        campaigns.add_asset(campaign["id"], "brief.pdf", io.BytesIO(data), len(data) + 1000)
    assert not list((campaigns.root() / campaign["id"]).glob("assets/*"))
    assert campaigns.load(campaign["id"])["assets"] == []


def test_a_new_logo_keeps_the_old_one_as_a_reference_file():
    campaign = campaigns.create(fields())
    _data, first = add(campaign["id"], "old.png", png(), role="logo")
    data, second = add(campaign["id"], "new.png", png(), role="logo")
    assert data["logo"] == second["id"]
    assert {a["id"]: a["role"] for a in data["assets"]} == {first["id"]: "reference",
                                                           second["id"]: "logo"}


def test_file_names_are_sanitised():
    campaign = campaigns.create(fields())
    _data, asset = add(campaign["id"], r"..\..\evil<name>.png", png())
    assert asset["name"] == "evil_name_.png"
    path, _ = campaigns.asset_path(campaign["id"], asset["id"])
    assert path.parent == campaigns.root() / campaign["id"] / "assets"


# -------------------------------------------------- duplicate and removal

def test_duplicate_is_independent_with_its_own_asset_copies():
    source = campaigns.create(fields())
    add(source["id"], "logo.png", png(), role="logo")
    add(source["id"], "brief.pdf", PDF)
    copy = campaigns.duplicate(source["id"])
    source = campaigns.load(source["id"])
    assert copy["id"] != source["id"] and copy["name"] == "Sample campaign (copy)"
    assert copy["brief"] == BRIEF and len(copy["assets"]) == 2
    assert copy["logo"] and copy["logo"] != source["logo"]
    assert {a["id"] for a in copy["assets"]}.isdisjoint({a["id"] for a in source["assets"]})
    campaigns.remove(copy["id"], confirm=True)
    for asset in source["assets"]:                         # the original keeps its files
        assert campaigns.asset_path(source["id"], asset["id"])[0].is_file()


def test_remove_needs_confirmation_and_stays_inside_campaign_storage(tmp_path):
    campaign = campaigns.create(fields())
    add(campaign["id"], "brief.pdf", PDF)
    with pytest.raises(campaigns.CampaignError, match="confirmation"):
        campaigns.remove(campaign["id"])
    assert campaigns.load(campaign["id"])
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("user data", encoding="utf-8")
    link = campaigns.root() / campaign["id"] / "assets" / "link"
    try:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                       check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            link = None
    campaigns.remove(campaign["id"], confirm=True)
    assert not (campaigns.root() / campaign["id"]).exists()
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "user data"
    with pytest.raises(campaigns.CampaignError):
        campaigns.load(campaign["id"])


@pytest.mark.parametrize("bad", ["../x", "cmp_123", "cmp_zzzzzzzzzzzz", "", None, 5])
def test_ids_are_validated(bad):
    with pytest.raises(campaigns.CampaignError):
        campaigns.load(bad)


def test_a_damaged_profile_is_reported_not_deleted():
    good = campaigns.create(fields())
    broken = campaigns.root() / "cmp_0123456789ab"
    broken.mkdir()
    (broken / "campaign.json").write_text("{not json", encoding="utf-8")
    listed = {c["id"]: c for c in campaigns.list_campaigns()}
    assert listed[good["id"]]["name"] == "Sample campaign"
    assert listed["cmp_0123456789ab"]["error"]
    assert (broken / "campaign.json").exists()


# --------------------------------------------------------- Studio routes

@pytest.fixture
def studio(tmp_path):
    import dashboard
    httpd = dashboard.make_server(tmp_path / "projects", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd, f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()
    httpd.app.close()
    thread.join()


def call(base, path, data=None, token=None, raw=None, content_type="application/json"):
    headers = {"X-Chopify-Token": token} if token else {}
    body = raw if raw is not None else (json.dumps(data).encode() if data is not None else None)
    if body is not None:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(base + path, data=body, headers=headers)
    with urllib.request.urlopen(req) as r:
        return r.status, r.read(), r.headers


def test_studio_campaign_routes_end_to_end(studio):
    httpd, base = studio
    token = httpd.app.token
    status, body, _ = call(base, "/api/campaigns", {"fields": fields()}, token)
    created = json.loads(body)
    assert status == 201 and created["brief"] == BRIEF
    cid = created["id"]
    status, body, _ = call(base, f"/api/campaigns/{cid}/upload?name=logo.png&role=logo",
                           token=token, raw=png(), content_type="application/octet-stream")
    uploaded = json.loads(body)
    assert status == 201 and uploaded["campaign"]["logo"] == uploaded["asset"]["id"]
    _, body, headers = call(base, f"/campaign-asset/{cid}/{uploaded['asset']['id']}")
    assert body == png() and headers["Content-Type"] == "image/png"
    assert headers["X-Content-Type-Options"] == "nosniff"
    revision = uploaded["campaign"]["revision"]
    _, body, _ = call(base, f"/api/campaigns/{cid}/save",
                      {"fields": fields(notes="edited"), "revision": revision}, token)
    assert json.loads(body)["notes"] == "edited"
    with pytest.raises(urllib.error.HTTPError) as stale:
        call(base, f"/api/campaigns/{cid}/save",
             {"fields": fields(notes="stale"), "revision": revision}, token)
    assert stale.value.code == 409
    _, body, _ = call(base, f"/api/campaigns/{cid}/duplicate", {}, token)
    copy = json.loads(body)
    _, body, _ = call(base, "/api/campaigns")
    assert {c["id"] for c in json.loads(body)["campaigns"]} == {cid, copy["id"]}
    with pytest.raises(urllib.error.HTTPError) as unconfirmed:
        call(base, f"/api/campaigns/{copy['id']}/remove", {}, token)
    assert unconfirmed.value.code == 400
    call(base, f"/api/campaigns/{copy['id']}/remove", {"confirm": True}, token)
    _, body, _ = call(base, "/api/campaigns")
    assert [c["id"] for c in json.loads(body)["campaigns"]] == [cid]


def test_studio_refuses_bad_uploads_and_missing_tokens(studio):
    httpd, base = studio
    token = httpd.app.token
    cid = campaigns.create(fields())["id"]
    with pytest.raises(urllib.error.HTTPError) as no_token:
        call(base, f"/api/campaigns/{cid}/upload?name=logo.png&role=logo", raw=png(),
             content_type="application/octet-stream")
    assert no_token.value.code == 403
    with pytest.raises(urllib.error.HTTPError) as wrong:
        call(base, f"/api/campaigns/{cid}/upload?name=run.exe", token=token, raw=b"MZ" * 20,
             content_type="application/octet-stream")
    assert wrong.value.code == 400 and b"not accepted" in wrong.value.read()
    with pytest.raises(urllib.error.HTTPError) as missing:
        call(base, "/campaign-asset/cmp_0123456789ab/ast_0123456789ab")
    assert missing.value.code == 404
    assert campaigns.load(cid)["assets"] == []
