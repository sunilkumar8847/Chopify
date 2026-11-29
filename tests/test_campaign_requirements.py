"""Phase 11: AI campaign requirement interpreter (mocked AI, no real requests)."""
import io
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

import campaign_requirements as cr
import campaigns
from ai.base import QuotaExhausted, RateLimited

BRIEF = """SAMPLE CAMPAIGN BRIEF (test data)

Goal: grow awareness of the Sample Team esports roster.
Our audience is gamers aged 16-30 who watch competitive shooters.
Clips must start with a strong hook in the first 3 seconds.
Every clip should tell a short story with buildup and a clear payoff.
Clips must be at least 15 seconds long.
Clips must be no longer than 60 seconds.
Export vertical 9:16 video.
The logo must stay visible for the whole clip.
Burn in captions for all speech.
Use the hashtags #SampleTeam #Esports in every post.
Mention @SampleTeam in the caption.
Do not use clips that show gambling or betting.
Posts must stay up for at least 30 days.
Thank you for joining this campaign and good luck with your clips everyone.
"""


def fake_extract(text):
    """A deterministic stand-in for the model: one item per recognisable line."""
    reqs, unclear = [], []
    for line in [l.strip() for l in text.splitlines() if l.strip()]:
        low = line.lower()
        cat = value = None
        number = re.search(r"(\d+)\s*(?:seconds|s)\b", low)
        if "logo" in low and ("whole" in low or "entire" in low or number):
            cat, value = "editing.logo_duration", number[1] if number else "entire clip"
        elif "logo" in low and any(w in low for w in ("corner", "top", "bottom")):
            cat, value = "editing.logo_position", line
        elif "logo" in low:
            cat, value = "editing.logo", line
        elif "hook" in low:
            cat, value = "discovery.hook", f"hook within {number[1] if number else '?'} s"
        elif "story" in low or "payoff" in low:
            cat, value = "discovery.storytelling", line
        elif "at least" in low and number and "clip" in low:
            cat, value = "discovery.min_duration", number[1]
        elif ("no longer than" in low or "maximum" in low) and number:
            cat, value = "discovery.max_duration", number[1]
        elif re.search(r"\b\d+:\d+\b", low) or "vertical" in low:
            ratio = re.search(r"\b(\d+:\d+)\b", low)
            cat, value = "editing.aspect_ratio", ratio[1] if ratio else "9:16"
        elif "caption" in low and "@" not in low:
            cat, value = "editing.captions", line
        elif "#" in line:
            cat, value = "publication.hashtags", " ".join(re.findall(r"#\w+", line))
        elif "@" in line:
            cat, value = "publication.mentions", " ".join(re.findall(r"@\w+", line))
        elif low.startswith("do not") or "never" in low:
            cat, value = "restrictions.prohibited", line
        elif "audience" in low:
            cat, value = "identity.audience", line
        elif low.startswith("goal"):
            cat, value = "identity.objective", line
        elif "stay up" in low:
            cat, value = "publication.availability", "30 days"
        elif "public" in low or "unlisted" in low or "private" in low:
            cat, value = "publication.privacy", ("unlisted" if "unlisted" in low else
                                                 "private" if "private" in low else "public")
        elif line.endswith("?"):
            unclear.append({"quote": line, "question": "What does this mean?"})
        if cat:
            hard = "should" not in low and any(w in low for w in ("must", "do not", "never",
                                                                  "every"))
            applies = [p for p in ("tiktok", "youtube", "instagram") if f"on {p}" in low]
            reqs.append({"category": cat, "instruction": line, "value": str(value),
                         "type": "hard" if hard else "soft" if "should" in low else "info",
                         "verification": "automatic" if cat.startswith(("discovery.m", "editing.a",
                                                                        "publication.h"))
                         else "manual", "confidence": 0.9, "quote": line,
                         "status": "confirmed", "applies_to": applies})
    return {"requirements": reqs, "conflicts": [], "unclear": unclear}


def part(prompt):
    return prompt.split("TEXT TO ANALYSE:\n<<<\n", 1)[1].rsplit("\n>>>", 1)[0]


class FakeAI:
    """Extraction requests go to ``answer``; targeted repair requests (Phase 11
    fix) to ``repair`` (default: completes nothing)."""
    def __init__(self, answer=None, repair=None):
        self.prompts = []
        self.repairs = []
        self.answer = answer or (lambda prompt, n: fake_extract(part(prompt)))
        self.repair = repair or (lambda prompt: {"items": []})

    def __call__(self, system, user, schema):
        if system == cr.REPAIR_SYSTEM:
            assert schema == cr.REPAIR_SCHEMA
            self.repairs.append(user)
            result = self.repair(user)
            if isinstance(result, Exception):
                raise result
            return result
        assert system == cr.SYSTEM and schema == cr.RESPONSE_SCHEMA
        self.prompts.append(user)
        result = self.answer(user, len(self.prompts))
        if isinstance(result, Exception):
            raise result
        return result


def campaign(brief=BRIEF, name="Sample", platforms=("youtube", "tiktok")):
    return campaigns.create({"name": name, "brief": brief, "platforms": list(platforms)})


def by_cat(doc, category):
    return [r for r in doc["requirements"] if r["category"] == category]


# ------------------------------------------------------------- extraction

def test_complete_brief_extraction_keeps_quotes_exact_and_brief_unchanged():
    c = campaign()
    ai = FakeAI()
    doc = cr.analyze(c["id"], generate=ai)
    assert len(ai.prompts) == len(cr.split(BRIEF)) == 2    # at most 12 instruction lines a part
    assert campaigns.load(c["id"])["brief"] == BRIEF
    assert doc["state"] == "draft" and doc["schema_version"] == cr.SCHEMA_VERSION
    for r in doc["requirements"]:
        assert r["quote"] in BRIEF and r["quote_found"] == "exact"
        assert set(r) >= {"id", "category", "instruction", "value", "type", "verification",
                          "confidence", "quote", "status", "applies_to", "source"}
        assert r["type"] in cr.TYPES and r["verification"] in cr.VERIFICATIONS
        assert r["status"] in cr.STATUSES and 0 <= r["confidence"] <= 1
    assert by_cat(doc, "discovery.min_duration")[0]["value"] == 15
    assert by_cat(doc, "discovery.max_duration")[0]["value"] == 60
    assert by_cat(doc, "editing.aspect_ratio")[0]["value"] == "9:16"
    assert by_cat(doc, "publication.hashtags")[0]["value"] == ["#SampleTeam", "#Esports"]
    assert by_cat(doc, "publication.mentions")[0]["value"] == ["@SampleTeam"]
    assert by_cat(doc, "restrictions.prohibited")[0]["type"] == "hard"
    assert not doc["conflicts"]
    # the closing pleasantry was not extracted by the AI: kept for review, not dropped
    unclassified = by_cat(doc, "restrictions.unclassified")
    assert [r["quote"] for r in unclassified] == [
        "SAMPLE CAMPAIGN BRIEF (test data)",
        "Thank you for joining this campaign and good luck with your clips everyone."]
    assert {r["status"] for r in unclassified} == {"requires_clarification"}
    assert {r["origin"] for r in unclassified} == {"coverage"}
    state = cr.state(c["id"])
    assert state["status"] == "draft" and state["counts"]["draft"]["conflicts"] == 0
    data = campaigns.load(c["id"])
    assert data["requirements_review"]["draft"]["revision"] == 1
    assert data["requirements"]["mentions"] == []          # Phase 10 profile field untouched


def test_logo_and_branding_extraction_marks_unspecified_position():
    c = campaign()
    doc = cr.analyze(c["id"], generate=FakeAI())
    logo = by_cat(doc, "editing.logo_duration")
    assert logo and logo[0]["value"] == "entire clip"
    assert by_cat(doc, "editing.logo_position") == []
    assert "editing.logo_position" in cr.unspecified(doc)       # not guessed
    assert "editing.resolution" in cr.unspecified(doc)


def test_story_and_hook_extraction():
    doc = cr.analyze(campaign()["id"], generate=FakeAI())
    hook = by_cat(doc, "discovery.hook")[0]
    assert hook["value"] == "hook within 3 s" and hook["type"] == "hard"
    assert "Clips must start with a strong hook in the first 3 seconds." == hook["quote"]
    story = by_cat(doc, "discovery.storytelling")[0]
    assert story["type"] == "soft" and "payoff" in story["quote"]


def test_platform_specific_requirements_do_not_conflict_across_platforms():
    brief = ("On TikTok posts must be public.\nOn YouTube posts must be unlisted.\n"
             "Use #fyp on TikTok only, on TikTok.\n")
    doc = cr.analyze(campaign(brief)["id"], generate=FakeAI())
    privacy = by_cat(doc, "publication.privacy")
    assert {(tuple(r["applies_to"]), r["value"]) for r in privacy} == {
        (("tiktok",), "public"), (("youtube",), "unlisted")}
    assert doc["conflicts"] == []
    assert by_cat(doc, "publication.hashtags")[0]["applies_to"] == ["tiktok"]


def test_missing_and_ambiguous_instructions_are_flagged_not_dropped():
    brief = "Clips must be no longer than 60 seconds.\nCan we use older streams too?\n"

    def answer(prompt, n):
        out = fake_extract(part(prompt))
        out["requirements"].append({"category": "editing.logo", "instruction": "Logo bottom",
                                    "value": "bottom", "type": "hard", "verification": "manual",
                                    "confidence": 0.9, "quote": "Put the logo at the bottom",
                                    "status": "confirmed", "applies_to": []})
        out["requirements"].append({"category": "identity.sources", "instruction": "Maybe VODs",
                                    "value": "VODs", "type": "soft", "verification": "manual",
                                    "confidence": 0.4, "quote": "Clips must be no longer",
                                    "status": "confirmed", "applies_to": []})
        return out
    doc = cr.analyze(campaign(brief)["id"], generate=FakeAI(answer))
    invented = by_cat(doc, "editing.logo")[0]
    assert invented["quote_found"] is False and invented["status"] == "ambiguous"
    assert any("not found" in n for n in invented["notes"])
    low = by_cat(doc, "identity.sources")[0]
    assert low["status"] == "ambiguous" and low["confidence"] == 0.4
    question = by_cat(doc, "restrictions.unclassified")[0]
    assert question["quote"] == "Can we use older streams too?"
    assert question["status"] == "requires_clarification"
    assert any("Question" in n for n in question["notes"])
    assert cr.counts(doc)["requires_clarification"] == 1


def test_contradictions_become_conflicts_that_block_approval():
    brief = ("Clips must be at least 90 seconds long.\nClips must be no longer than 60 seconds.\n"
             "Clips must be no longer than 45 seconds.\n")
    c = campaign(brief)
    doc = cr.analyze(c["id"], generate=FakeAI())
    reasons = [x["reason"] for x in doc["conflicts"]]
    assert any("cannot both apply" in r for r in reasons)               # 60 vs 45
    assert sum("longer than the maximum" in r for r in reasons) == 2     # 90 > 60, 90 > 45
    with pytest.raises(cr.RequirementsError, match="conflict"):
        cr.approve(c["id"], doc["revision"])
    # resolve: keep 60, drop 45 and the 90 minimum
    keep = [r for r in doc["requirements"] if r["value"] != 45 and r["value"] != 90]
    saved = cr.save_draft(c["id"], keep, [], doc["revision"])
    assert [x for x in saved["conflicts"] if not x["resolved"]] == []
    approved = cr.approve(c["id"], saved["revision"])
    assert by_cat(approved, "discovery.max_duration")[0]["value"] == 60


def test_ai_reported_conflicts_across_parts_are_linked(monkeypatch):
    monkeypatch.setattr(cr, "CHUNK_CHARS", 120)
    brief = ("Clips must be no longer than 60 seconds." + " Filler words." * 6 + "\n\n"
             + "Some more context lines here." * 3 + "\n\n"
             + "The logo must be in the top corner only.\n")

    def answer(prompt, n):
        out = fake_extract(part(prompt))
        if "top corner" in part(prompt):
            out["conflicts"].append({"quotes": ["The logo must be in the top corner only."],
                                     "earlier_ids": ["R1"], "reason": "Test conflict."})
        return out
    ai = FakeAI(answer)
    doc = cr.analyze(campaign(brief)["id"], generate=ai)
    assert len(ai.prompts) >= 3
    assert "R1 [discovery.max_duration] 60" in ai.prompts[-1]          # earlier context sent
    conflict = next(c for c in doc["conflicts"] if c["kind"] == "ai")
    cats = {r["category"] for r in doc["requirements"] if r["id"] in conflict["requirement_ids"]}
    assert cats == {"discovery.max_duration", "editing.logo_position"}


def test_long_brief_is_analysed_in_parts_without_losing_lines():
    lines = [f"Rule {n}: clips must never show sponsor {n} logos at all." for n in range(400)]
    brief = "\n".join(lines) + "\n"
    ai = FakeAI()
    doc = cr.analyze(campaign(brief)["id"], generate=ai)
    parts = cr.split(brief)
    assert len(parts) > 3 and len(ai.prompts) == len(parts)
    assert all(len(p) <= cr.CHUNK_CHARS + cr.CONTEXT_CHARS + cr.EARLIER_CHARS + 400
               for p in ai.prompts)
    assert any("older items omitted" in p for p in ai.prompts)
    assert all(len(cr.SYSTEM + p) // 3 + 50 + 3500 < 8000 for p in ai.prompts)  # Groq free TPM
    quoted = {r["quote"] for r in doc["requirements"]}
    assert all(line in quoted for line in lines)                        # nothing lost at seams
    assert "Earlier text (context only" in ai.prompts[1]
    assert "".join(brief[a:b] for a, b in parts) == brief


# ---------------------------------------------------- malformed and errors

def test_malformed_answers_are_repaired_or_retried():
    calls = []

    def answer(prompt, n):
        calls.append(prompt)
        if n == 1:
            return "this is not json"
        out = fake_extract(part(prompt))
        out["requirements"] += [
            {"category": "Hook", "instruction": "x", "quote": "Clips must start with a strong",
             "value": "", "type": "MUST", "verification": "robot", "confidence": 85,
             "status": "clear", "applies_to": ["Twitter", "myspace"]},
            {"category": "discovery.hook", "instruction": "", "quote": "", "value": ""},
            "garbage",
            {"category": "mystery", "instruction": "Unknown kind", "quote": "Goal: grow",
             "type": "info", "verification": "manual", "confidence": 1, "status": "confirmed"},
        ]
        return out
    doc = cr.analyze(campaign()["id"], generate=FakeAI(answer))
    assert "previous answer could not be used" in calls[1]
    fixed = next(r for r in doc["requirements"] if r["instruction"] == "x")
    assert fixed["category"] == "discovery.hook" and fixed["type"] == "hard"
    assert fixed["verification"] == "manual" and fixed["confidence"] == 0.85
    # an invalid enum is never silently accepted: the item is flagged for review
    assert fixed["status"] == "requires_clarification" and "verification" in fixed["missing"]
    assert fixed["applies_to"] == ["x"]
    assert any("Verification 'robot' is not valid" in n for n in fixed["notes"])
    assert any("myspace" in n for n in fixed["notes"])                  # rejected platform
    unknown = next(r for r in doc["requirements"] if r["instruction"] == "Unknown kind")
    assert unknown["category"] == "restrictions.other"
    assert unknown["status"] == "requires_clarification"
    garbage = next(r for r in doc["requirements"] if r["instruction"] == "garbage")
    assert garbage["status"] == "requires_clarification"                # kept, not dropped
    assert any("empty item(s)" in w for w in doc["analysis"]["warnings"])
    cr.validate_document(doc)


def test_a_part_that_stays_malformed_is_split_then_listed_for_review():
    c = campaign()
    ai = FakeAI(lambda p, n: {"nope": 1})
    doc = cr.analyze(c["id"], generate=ai)
    # each part: 2 tries, then halves (2 tries each), then quarters...
    assert len(ai.prompts) > 4
    assert doc["analysis"]["incomplete_parts"]
    lines = [line for line in BRIEF.splitlines() if len(line.split()) >= 4]
    flagged = {r["quote"] for r in doc["requirements"]
               if r["category"] == "restrictions.unclassified"}
    assert all(line in flagged for line in lines)                       # nothing lost
    assert all(r["status"] == "requires_clarification" for r in doc["requirements"])
    cr.validate_document(doc)


def test_rate_limits_wait_and_retry():
    waits = []

    def answer(prompt, n):
        if n == 1:
            return RateLimited("429", provider="groq", retry_after=7)
        return fake_extract(part(prompt))
    doc = cr.analyze(campaign()["id"], generate=FakeAI(answer), sleep=waits.append)
    assert waits == [7.0] and doc["requirements"]
    assert any("Waiting 7 s" in w for w in doc["analysis"]["warnings"])


def test_quota_exhaustion_keeps_approved_requirements_and_cached_parts(monkeypatch):
    monkeypatch.setattr(cr, "CHUNK_CHARS", 200)
    c = campaign()
    first = cr.analyze(c["id"], generate=FakeAI())
    approved = cr.approve(c["id"], first["revision"])
    campaigns.update(c["id"], {**campaigns.load(c["id"]), "brief": BRIEF + "Extra line must be "
                               "followed by every clipper.\n"}, None)

    def answer(prompt, n):
        if "Extra line" in part(prompt):
            return QuotaExhausted("Groq daily tokens used up", provider="groq")
        return fake_extract(part(prompt))
    ai = FakeAI(answer)
    with pytest.raises(cr.AnalysisFailed, match="quota"):
        cr.analyze(c["id"], generate=ai)
    assert cr.approved_requirements(c["id"]) == approved                # untouched
    assert cr.state(c["id"])["status"] == "approved" and cr.state(c["id"])["draft"] is None
    assert ai.prompts and all("Extra line" in part(p) for p in ai.prompts)  # the rest was cached
    again = FakeAI()
    doc = cr.analyze(c["id"], generate=again)
    assert len(again.prompts) == 1 and doc["analysis"]["cached_parts"] >= 1
    assert cr.approved_requirements(c["id"]) == approved


def test_gateway_route_and_hints(monkeypatch):
    sent = {}

    class Gate:
        def __init__(self, routes):
            self.routes = routes

        def settings(self):
            return {"routes": self.routes}

        def generate(self, system, user, schema=None, route=None, **hints):
            sent.update(route=route, hints=hints, schema=schema)
            return type("R", (), {"data": {"requirements": [], "conflicts": [], "unclear": []}})()
    from ai import gateway
    monkeypatch.setattr(gateway, "get", lambda: Gate({"generate": {"provider": "groq",
                                                                   "model": "openai/gpt-oss-20b"}}))
    cr.gateway_generate("s", "u", cr.RESPONSE_SCHEMA)
    assert sent["route"] is None                                       # the configured route
    assert sent["hints"] == {"reasoning": "low", "max_output_tokens": 3500}
    monkeypatch.setattr(gateway, "get", lambda: Gate({}))
    cr.gateway_generate("s", "u", cr.RESPONSE_SCHEMA)
    assert sent["route"] == "groq:openai/gpt-oss-20b"                   # Groq GPT-OSS-20B default


# ------------------------------------------------------- review and approval

def test_edit_add_remove_and_approve():
    c = campaign()
    doc = cr.analyze(c["id"], generate=FakeAI())
    reqs = [dict(r) for r in doc["requirements"] if r["category"] != "restrictions.unclassified"]
    hook = next(r for r in reqs if r["category"] == "discovery.hook")
    hook["value"] = "hook within 2 s"
    reqs.append({"id": None, "category": "editing.logo_position", "instruction":
                 "Logo in the top-right corner", "value": "top right", "type": "hard",
                 "verification": "manual", "status": "confirmed", "quote": "", "applies_to": []})
    saved = cr.save_draft(c["id"], reqs, [], doc["revision"])
    assert saved["revision"] == 2 and saved["user_modified"]
    edited = next(r for r in saved["requirements"] if r["category"] == "discovery.hook")
    assert edited["value"] == "hook within 2 s" and edited["edited"] and edited["id"] == hook["id"]
    added = by_cat(saved, "editing.logo_position")[0]
    assert added["origin"] == "user" and cr.REQ_ID.match(added["id"])
    assert {r["category"] for r in saved["removed"]} == {"restrictions.unclassified"}
    with pytest.raises(campaigns.Conflict):
        cr.save_draft(c["id"], reqs, [], doc["revision"])               # stale tab
    with pytest.raises(cr.RequirementsError, match="Type"):
        cr.save_draft(c["id"], [{**reqs[0], "type": "maybe"}], [], saved["revision"])
    assert cr.approved_requirements(c["id"]) is None                   # drafts are not exposed
    approved = cr.approve(c["id"], saved["revision"])
    assert approved["state"] == "approved" and approved["approved_version"] >= 1
    assert cr.approved_requirements(c["id"])["requirements"] == approved["requirements"]
    s = cr.state(c["id"])
    assert s["status"] == "approved" and s["draft"] is None
    data = campaigns.load(c["id"])
    assert data["structured"] == {"approved_version": approved["approved_version"],
                                  "file": "requirements/approved.json"}
    assert data["brief"] == BRIEF


def test_resolving_an_ai_conflict_with_a_note():
    brief = "Clips must be no longer than 60 seconds.\nThe logo must stay visible for the whole clip.\n"

    def answer(prompt, n):
        out = fake_extract(part(prompt))
        out["conflicts"] = [{"quotes": ["Clips must be no longer than 60 seconds.",
                                        "The logo must stay visible for the whole clip."],
                             "earlier_ids": [], "reason": "Test"}]
        return out
    c = campaign(brief)
    doc = cr.analyze(c["id"], generate=FakeAI(answer))
    conflict = doc["conflicts"][0]
    assert len(conflict["requirement_ids"]) == 2
    saved = cr.save_draft(c["id"], doc["requirements"],
                          [{"id": conflict["id"], "resolved": True, "resolution": "Both apply"}],
                          doc["revision"])
    assert saved["conflicts"][0]["resolution"] == "Both apply"
    cr.approve(c["id"], saved["revision"])


def test_reanalysis_preserves_versions_and_asks_before_replacing():
    c = campaign()
    first = cr.analyze(c["id"], generate=FakeAI())
    approved = cr.approve(c["id"], first["revision"])
    ai = FakeAI()
    assert cr.analyze(c["id"], generate=ai) == {"unchanged": True, "state": "approved"}
    assert ai.prompts == []                                             # nothing sent
    campaigns.update(c["id"], {**campaigns.load(c["id"]),
                               "brief": BRIEF.replace("60 seconds", "45 seconds")}, None)
    second = cr.analyze(c["id"], generate=FakeAI())
    assert by_cat(second, "discovery.max_duration")[0]["value"] == 45
    assert cr.approved_requirements(c["id"]) == approved                # still the old one
    s = cr.state(c["id"])
    assert s["status"] == "approved" and s["draft"] and s["brief_changed"]["approved"]
    edited = cr.save_draft(c["id"], second["requirements"][:3], [], second["revision"])
    with pytest.raises(cr.NeedsConfirmation) as ask:
        cr.analyze(c["id"], generate=FakeAI())
    assert ask.value.reason == "draft_modified"
    with pytest.raises(cr.NeedsConfirmation) as ask:
        cr.approve(c["id"], edited["revision"])
    assert ask.value.reason == "approved_exists"
    newest = cr.approve(c["id"], edited["revision"], replace_approved=True)
    assert newest["approved_version"] > approved["approved_version"]
    kinds = [v["kind"] for v in cr.state(c["id"])["versions"]]
    assert kinds == ["analysis", "approved", "analysis", "approved"]
    old = cr.version(c["id"], approved["approved_version"])
    assert old["requirements"] == approved["requirements"]              # previous approval kept
    # edit approved -> draft -> discard keeps a snapshot
    draft = cr.edit_approved(c["id"])
    assert draft["state"] == "draft"
    cr.discard_draft(c["id"], confirm=True)
    assert [v["kind"] for v in cr.state(c["id"])["versions"]][-1] == "draft-discarded"
    assert cr.approved_requirements(c["id"]) == newest


def test_reference_documents_are_read_and_media_is_listed_as_skipped():
    c = campaign("Clips must be no longer than 60 seconds.\n")
    text = "Use the hashtags #FromDoc in every post.\n"
    campaigns.add_asset(c["id"], "rules.txt", io.BytesIO(text.encode()), len(text))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", '<w:document><w:body><w:p><w:r><w:t>Mention '
                   '@DocTeam in the caption.</w:t></w:r></w:p></w:body></w:document>')
    data = buf.getvalue()
    campaigns.add_asset(c["id"], "brief.docx", io.BytesIO(data), len(data))
    png = (b"\x89PNG\r\n\x1a\n" + b"\0" * 40)
    campaigns.add_asset(c["id"], "logo.png", io.BytesIO(png), len(png), role="logo")
    doc = cr.analyze(c["id"], generate=FakeAI())
    names = {s["name"] for s in doc["analysis"]["sources"]}
    assert names == {"Campaign brief", "rules.txt", "brief.docx"}
    assert by_cat(doc, "publication.hashtags")[0]["source"]["name"] == "rules.txt"
    assert by_cat(doc, "publication.mentions")[0]["quote"] == "Mention @DocTeam in the caption."
    assert [s["name"] for s in doc["analysis"]["skipped"]] == ["logo.png"]


def test_pdf_text_is_read_without_extra_libraries(tmp_path):
    import zlib
    stream = zlib.compress(b"BT /F1 12 Tf (Clips must be no longer than 30 seconds.) Tj ET")
    pdf = (b"%PDF-1.4\n1 0 obj<</Length " + str(len(stream)).encode()
           + b" /Filter /FlateDecode>>stream\n" + stream + b"\nendstream endobj\n%%EOF")
    path = tmp_path / "x.pdf"
    path.write_bytes(pdf)
    assert "no longer than 30 seconds" in cr.extract_text(path, ".pdf")


def test_empty_brief_and_too_many_parts_are_refused(monkeypatch):
    with pytest.raises(cr.RequirementsError, match="empty"):
        cr.analyze(campaign("   ")["id"], generate=FakeAI())
    monkeypatch.setattr(cr, "MAX_PARTS", 2)
    monkeypatch.setattr(cr, "CHUNK_CHARS", 100)
    ai = FakeAI()
    with pytest.raises(cr.RequirementsError, match="limit"):
        cr.analyze(campaign(BRIEF)["id"], generate=ai)
    assert ai.prompts == []


# -------------------------------------------------- isolation and storage

def test_campaigns_are_isolated_and_duplicates_carry_requirements():
    a = campaign(name="A")
    b = campaign("Clips must be no longer than 30 seconds.\n", name="B")
    da = cr.approve(a["id"], cr.analyze(a["id"], generate=FakeAI())["revision"])
    db = cr.analyze(b["id"], generate=FakeAI())
    assert by_cat(db, "discovery.max_duration")[0]["value"] == 30
    assert by_cat(cr.approved_requirements(a["id"]), "discovery.max_duration")[0]["value"] == 60
    assert cr.approved_requirements(b["id"]) is None
    copy = campaigns.duplicate(a["id"])
    dup = cr.approved_requirements(copy["id"])
    assert dup["campaign_id"] == copy["id"] and dup["requirements"] == da["requirements"]
    assert campaigns.load(copy["id"])["structured"]["approved_version"] == da["approved_version"]
    campaigns.remove(copy["id"], confirm=True)
    assert cr.approved_requirements(a["id"]) == da


def test_profile_saves_keep_requirement_state():
    c = campaign()
    doc = cr.analyze(c["id"], generate=FakeAI())
    cr.approve(c["id"], doc["revision"])
    data = campaigns.load(c["id"])
    campaigns.update(c["id"], {**data, "notes": "changed"}, data["revision"])
    data = campaigns.load(c["id"])
    assert data["notes"] == "changed" and data["requirements_review"]["approved"]
    assert data["structured"]["file"] == "requirements/approved.json"


def test_requirements_persist_after_restart():
    c = campaign()
    approved = cr.approve(c["id"], cr.analyze(c["id"], generate=FakeAI())["revision"])
    out = subprocess.run(
        [os.sys.executable, "-c", "import campaign_requirements as r, json, sys;"
         "d = r.approved_requirements(sys.argv[1]); s = r.state(sys.argv[1]);"
         "print(json.dumps([s['status'], len(d['requirements']), d['approved_version']]))",
         c["id"]], cwd=Path(cr.__file__).parent, capture_output=True, text=True, check=True,
        env=os.environ)
    assert json.loads(out.stdout) == ["approved", len(approved["requirements"]),
                                      approved["approved_version"]]


# -------------------------------------------------------------- Studio

@pytest.fixture
def studio(tmp_path, monkeypatch):
    import dashboard
    monkeypatch.setattr(cr, "gateway_generate", FakeAI())
    httpd = dashboard.make_server(tmp_path / "projects", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd, f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()
    httpd.app.close()
    thread.join()


def call(base, path, data=None, token=None):
    headers = {"X-Chopify-Token": token, "Content-Type": "application/json"} if token else {}
    req = urllib.request.Request(base + path, headers=headers,
                                 data=json.dumps(data).encode() if data is not None else None)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def wait_job(base, cid):
    for _ in range(100):
        _, data = call(base, f"/api/campaigns/{cid}/requirements")
        if data["job"] and data["job"]["status"] != "running":
            return data
        time.sleep(0.05)
    raise AssertionError("analysis did not finish")


def test_studio_routes_analyze_review_approve(studio):
    httpd, base = studio
    token = httpd.app.token
    cid = campaign()["id"]
    status, data = call(base, f"/api/campaigns/{cid}/requirements")
    assert status == 200 and data["status"] == "not_analyzed"
    assert len(data["taxonomy"]["categories"]) == len(cr.TAXONOMY)
    status, job = call(base, f"/api/campaigns/{cid}/requirements/analyze", {}, token)
    assert status == 202 and job["status"] == "running"
    data = wait_job(base, cid)
    assert data["job"]["status"] == "done" and data["status"] == "draft"
    draft = data["draft"]
    status, saved = call(base, f"/api/campaigns/{cid}/requirements/save",
                         {"revision": draft["revision"], "requirements": draft["requirements"],
                          "conflicts": []}, token)
    assert status == 200 and saved["revision"] == 2
    status, _ = call(base, f"/api/campaigns/{cid}/requirements/analyze", {}, token)
    assert status == 409                                                 # edited draft: ask first
    status, approved = call(base, f"/api/campaigns/{cid}/requirements/approve",
                            {"revision": 2}, token)
    assert status == 200 and approved["state"] == "approved"
    status, again = call(base, f"/api/campaigns/{cid}/requirements/analyze", {}, token)
    data = wait_job(base, cid)
    assert "Nothing changed" in data["job"]["message"] and data["draft"] is None
    status, _ = call(base, f"/api/campaigns/{cid}/requirements/edit-approved", {}, token)
    _, data = call(base, f"/api/campaigns/{cid}/requirements")
    status, body = call(base, f"/api/campaigns/{cid}/requirements/approve",
                        {"revision": data["draft"]["revision"]}, token)
    assert status == 409 and body["needs_confirmation"] == "approved_exists"
    status, v = call(base, f"/api/campaigns/{cid}/requirements/versions/1")
    assert status == 200 and v["snapshot"]["kind"] == "analysis"
    status, _ = call(base, f"/api/campaigns/{cid}/requirements/discard", {}, token)
    assert status == 400
    status, _ = call(base, f"/api/campaigns/{cid}/requirements/save",
                     {"revision": 1, "requirements": [], "conflicts": []})
    assert status == 403                                                 # no token


def test_studio_reports_analysis_failures(studio, monkeypatch):
    httpd, base = studio
    monkeypatch.setattr(cr, "gateway_generate",
                        FakeAI(lambda p, n: QuotaExhausted("daily limit", provider="groq")))
    cid = campaign()["id"]
    call(base, f"/api/campaigns/{cid}/requirements/analyze", {}, httpd.app.token)
    data = wait_job(base, cid)
    assert data["job"]["status"] == "failed" and "quota" in data["job"]["error"]
    assert data["status"] == "not_analyzed"
