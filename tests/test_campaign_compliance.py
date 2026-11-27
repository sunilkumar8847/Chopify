"""Phase 14: compliance checks on real rendered clips (mocked AI only)."""
import io
import json

import pytest

import campaign_compliance as cc
import campaign_render
import campaign_requirements as cr
import campaigns
import projects
from test_campaign_render import logo_png, render_project
from test_campaign_requirements import FakeAI

BRIEF = """Clips must be vertical 9:16 video.
The logo must stay visible for the whole clip.
Clips must be at least 5 seconds long.
Clips must be no longer than 45 seconds.
Use the hashtags #SampleTag in every post.
Posts must stay up for at least 30 days.
"""


def make_campaign(brief=BRIEF, ai_requirement=True):
    c = campaigns.create({"name": "Check campaign", "brief": brief, "platforms": ["youtube"]})
    data = logo_png()
    campaigns.add_asset(c["id"], "logo.png", io.BytesIO(data), len(data), role="logo")
    doc = cr.analyze(c["id"], generate=FakeAI())
    reqs = [r for r in doc["requirements"] if r["category"] != "restrictions.unclassified"]
    if ai_requirement:
        reqs.append({"id": None, "category": "discovery.required_moments",
                     "instruction": "The clip must show a clutch round", "value": "clutch round",
                     "type": "hard", "verification": "ai_assisted", "status": "confirmed",
                     "quote": "", "applies_to": []})
    saved = cr.save_draft(c["id"], reqs, [], doc["revision"])
    cr.approve(c["id"], saved["revision"])
    return c["id"]


def rendered(tmp_path, cid, settings=None):
    if settings:
        info = campaign_render.load(cid)
        merged = json.loads(json.dumps(info["settings"]))
        for key, value in settings.items():
            if isinstance(value, dict):
                merged[key].update(value)
            else:
                merged[key] = value
        campaign_render.save(cid, merged, info["revision"])
    path, video = render_project(tmp_path, cid)
    state = projects.run_project(path, action="render")
    assert state["status"] == "complete", state.get("error")
    clip = next((path / "clips").glob("*.mp4"))
    return path, clip


def ai_pass(system, user, schema):
    assert "Clip transcript" in user and "clutch round" in user
    return {"results": [{"id": "R1", "verdict": "pass", "explanation": "They say clutch round.",
                         "evidence": "clutch round"}]}


def row(report, category):
    return next(r for r in report["results"] if r["category"] == category)


PUBLICATION = {"metadata": {"title": "Clutch", "description": "Great play #SampleTag",
                            "hashtags": ["Shorts"]}}


def test_passing_clip_with_measured_metadata_and_transcript_evidence(tmp_path):
    cid = make_campaign()
    path, clip = rendered(tmp_path, cid)
    report = cc.check(tmp_path / "projects", cid, path.name, clip.name, generate=ai_pass,
                      publication=PUBLICATION)
    assert row(report, "media.integrity")["status"] == "pass"
    assert row(report, "editing.aspect_ratio")["status"] == "pass"
    assert row(report, "discovery.min_duration")["status"] == "pass"
    assert row(report, "discovery.max_duration")["method"] == "measured"
    logo = row(report, "editing.logo_duration")
    assert logo["status"] == "pass" and "10 of 10" in logo["evidence"][0]
    assert row(report, "publication.hashtags")["status"] == "pass"
    ai = row(report, "discovery.required_moments")
    assert ai["status"] == "pass" and ai["evidence"] == ['transcript: "clutch round"']
    assert "picture was not inspected" in ai["explanation"]
    assert row(report, "publication.availability")["status"] == "manual_check"   # never passed
    assert row(report, "editing.captions")["status"] == "not_specified"
    assert report["overall"] == "manual_check" and report["counts"]["needs_fix"] == 0
    saved = cc.report(tmp_path / "projects", cid, path.name, clip.name, PUBLICATION)
    assert saved["stale"] is False and saved["sha256"] == report["sha256"]
    assert "does not guarantee" in report["disclaimer"]


def test_failures_get_explanations_and_fixes(tmp_path):
    brief = BRIEF.replace("9:16", "1:1").replace("at least 5", "at least 20")
    cid = make_campaign(brief)
    path, clip = rendered(tmp_path, cid, {"aspect": "9:16",
                                           "logo": {"timing": "start", "seconds": 2}})
    report = cc.check(tmp_path / "projects", cid, path.name, clip.name,
                      generate=lambda *a: {"results": [{"id": "R1", "verdict": "fail",
                                                        "explanation": "No clutch.",
                                                        "evidence": "this clutch"}]},
                      publication={"metadata": {"title": "x", "description": "no tags"}})
    for category in ("editing.aspect_ratio", "discovery.min_duration", "editing.logo_duration",
                     "publication.hashtags", "discovery.required_moments"):
        r = row(report, category)
        assert r["status"] == "needs_fix", (category, r)
        assert r["fix"] and r["explanation"]
    assert "#SampleTag" in row(report, "publication.hashtags")["fix"]
    assert report["overall"] == "needs_fix" and report["overall_label"] == "Needs Fix"


def test_on_screen_text_is_read_back_by_ocr(tmp_path):
    cid = make_campaign(BRIEF.replace("Use the hashtags #SampleTag in every post.",
                                      "Every clip must show #SampleTag on screen in the video."))
    path, clip = rendered(tmp_path, cid)
    report = cc.check(tmp_path / "projects", cid, path.name, clip.name, generate=ai_pass)
    tag = row(report, "publication.hashtags")
    assert tag["method"] == "ocr" and tag["status"] == "pass", tag


def test_description_not_prepared_and_ai_failures_are_unable_to_verify(tmp_path):
    cid = make_campaign()
    path, clip = rendered(tmp_path, cid)

    def broken(*a):
        raise RuntimeError("Groq daily limit reached")
    report = cc.check(tmp_path / "projects", cid, path.name, clip.name, generate=broken)
    assert row(report, "publication.hashtags")["status"] == "unable_to_verify"
    ai = row(report, "discovery.required_moments")
    assert ai["status"] == "unable_to_verify" and "daily limit" in ai["explanation"]
    assert any("could not run" in n for n in report["notes"])
    # an invented quotation is not accepted as evidence
    report = cc.check(tmp_path / "projects", cid, path.name, clip.name,
                      generate=lambda *a: {"results": [{"id": "R1", "verdict": "pass",
                                                        "explanation": "Yes",
                                                        "evidence": "he wins the final match"}]})
    ai = row(report, "discovery.required_moments")
    assert ai["status"] == "unable_to_verify" and "not found" in ai["explanation"]
    assert cc.check(tmp_path / "projects", cid, path.name, clip.name,
                    generate=lambda *a: "garbage")["results"]


def test_ai_answers_are_cached_per_clip(tmp_path):
    cid = make_campaign()
    path, clip = rendered(tmp_path, cid)
    calls = []

    def counted(*a):
        calls.append(1)
        return ai_pass(*a)
    cc.check(tmp_path / "projects", cid, path.name, clip.name, generate=counted)
    cc.check(tmp_path / "projects", cid, path.name, clip.name, generate=counted)
    assert len(calls) == 1


def test_corrupted_and_missing_media(tmp_path):
    cid = make_campaign()
    path, clip = rendered(tmp_path, cid)
    data = clip.read_bytes()
    clip.write_bytes(data[: len(data) // 3])                         # truncated
    report = cc.check(tmp_path / "projects", cid, path.name, clip.name, generate=ai_pass)
    assert row(report, "media.integrity")["status"] == "needs_fix"
    assert report["overall"] == "needs_fix"
    clip.unlink()
    with pytest.raises(cc.ComplianceError, match="missing"):
        cc.check(tmp_path / "projects", cid, path.name, clip.name, generate=ai_pass)
    assert cc.report(tmp_path / "projects", cid, path.name, clip.name)["stale"] is True


def test_reports_go_stale_when_the_clip_or_requirements_change(tmp_path):
    cid = make_campaign()
    path, clip = rendered(tmp_path, cid)
    cc.check(tmp_path / "projects", cid, path.name, clip.name, generate=ai_pass)
    assert cc.report(tmp_path / "projects", cid, path.name, clip.name)["stale"] is False
    draft = cr.edit_approved(cid)
    reqs = [r for r in draft["requirements"] if r["category"] != "publication.availability"]
    saved = cr.save_draft(cid, reqs, [], draft["revision"])
    cr.approve(cid, saved["revision"], replace_approved=True)
    stale = cc.report(tmp_path / "projects", cid, path.name, clip.name)
    assert stale["stale"] and "requirements changed" in stale["stale_reasons"][0]
    fresh = cc.check(tmp_path / "projects", cid, path.name, clip.name, generate=ai_pass)
    assert not any(r["category"] == "publication.availability" for r in fresh["results"])
    with open(clip, "ab") as f:
        f.write(b"\0")
    assert "clip changed" in cc.report(tmp_path / "projects", cid, path.name,
                                       clip.name)["stale_reasons"][0]


def test_unlinked_projects_and_unchecked_clips(tmp_path):
    cid = make_campaign()
    path, clip = rendered(tmp_path, cid)
    assert cc.report(tmp_path / "projects", cid, path.name, clip.name) is None
    projects.set_campaign(path, None)
    with pytest.raises(cc.ComplianceError, match="not linked"):
        cc.check(tmp_path / "projects", cid, path.name, clip.name, generate=ai_pass)
