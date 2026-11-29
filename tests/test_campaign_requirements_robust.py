"""Regression: real briefs must not fail because the AI omits fields.

Reported failure (campaign "GTA 6 x Foltyn"): Groq HTTP 400 "Generated JSON does
not match the expected schema ... /requirements/28 does not validate with
/properties/requirements/items/required" (missing verification, confidence,
quote, status, applies_to). Cause: the response schema was strict-mode
compatible, so Groq validated the whole answer and refused it because one
item of a long list was incomplete; Chopify then gave up. Mocked AI only.
"""
import io
import json
import zipfile

import pytest

import campaign_context
import campaign_requirements as cr
import campaigns
from ai.base import InvalidOutput, PermanentError, QuotaExhausted
from ai.providers.groq import strict_compatible
from test_campaign_requirements import FakeAI, fake_extract, part

GROQ_400 = ("Groq refused the request (HTTP 400): Generated JSON does not match the expected "
            "schema. Please adjust your prompt. See 'failed_generation' for more details. "
            "Error: error at /requirements/28: does not validate with "
            "/properties/requirements/items/required: missing properties: 'verification', "
            "'confidence', 'quote', 'status', 'applies_to'")


def full(line, category="restrictions.prohibited", **extra):
    return {"category": category, "instruction": line, "value": line, "type": "hard",
            "verification": "manual", "confidence": 0.9, "quote": line,
            "status": "confirmed", "applies_to": [], **extra}


def guide(n=29):
    return "\n".join(f"Rule {i}: do not post clip type number {i} anywhere." for i in range(1, n + 1)) + "\n"


def make(brief, name="Robust"):
    return campaigns.create({"name": name, "brief": brief, "platforms": ["youtube", "tiktok"]})


def docx(paragraphs, table=None):
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    if table:
        body += "<w:tbl>" + "".join(
            "<w:tr>" + "".join(f"<w:tc><w:p><w:r><w:t>{c}</w:t></w:r></w:p></w:tc>" for c in row)
            + "</w:tr>" for row in table) + "</w:tbl>"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", f'<w:document xmlns:w="w"><w:body>{body}</w:body></w:document>')
    return buf.getvalue()


def add_doc(cid, name, data):
    return campaigns.add_asset(cid, name, io.BytesIO(data), len(data))


# -------------------------------------------------------- the reported case

def test_schema_is_no_longer_sent_in_groq_strict_mode():
    assert strict_compatible(cr.RESPONSE_SCHEMA) is False      # JSON mode + our validation


def test_29th_requirement_missing_the_reported_fields(monkeypatch):
    monkeypatch.setattr(cr, "MAX_LINES_PER_PART", 100)          # all 29 in one answer
    brief = guide(29)
    lines = brief.splitlines()

    def answer(prompt, n):
        items = [full(line) for line in lines[:28]]
        items.append({"category": "restrictions.prohibited", "instruction": lines[28],
                      "value": lines[28], "type": "hard"})       # the 5 reported fields missing
        return {"requirements": items, "conflicts": [], "unclear": []}
    ai = FakeAI(answer, repair=lambda p: {"items": []})         # the repair cannot help
    doc = cr.analyze(make(brief)["id"], generate=ai)
    cr.validate_document(doc)
    reqs = doc["requirements"]
    assert sum(r["status"] == "confirmed" for r in reqs) == 28  # the valid items are kept
    bad = next(r for r in reqs if r["instruction"] == lines[28])
    assert bad["status"] == "requires_clarification"
    assert set(bad["missing"]) >= {"verification", "confidence", "quote", "status"}
    assert bad["quote"] == "" and bad["quote_found"] is False   # no invented quotation
    assert bad["confidence"] == 0.0 and bad["verification"] == "manual"
    assert len(ai.repairs) == 1 and "I1:" in ai.repairs[0]      # only that item re-requested
    assert "Rule 1:" not in ai.repairs[0].split("Items to complete:")[1]


def test_the_incomplete_item_is_completed_by_a_targeted_repair(monkeypatch):
    monkeypatch.setattr(cr, "MAX_LINES_PER_PART", 100)
    lines = guide(29).splitlines()

    def answer(prompt, n):
        items = [full(line) for line in lines[:28]] + [
            {"category": "restrictions.prohibited", "instruction": lines[28], "type": "hard"}]
        return {"requirements": items, "conflicts": [], "unclear": []}
    repaired = {"items": [{"id": "I1", "verification": "ai_assisted", "confidence": 0.8,
                           "quote": lines[28], "status": "confirmed", "applies_to": []}]}
    doc = cr.analyze(make(guide(29))["id"], generate=FakeAI(answer, repair=lambda p: repaired))
    item = next(r for r in doc["requirements"] if r["instruction"] == lines[28])
    assert item["status"] == "confirmed" and item["quote_found"] == "exact"
    assert item["verification"] == "ai_assisted" and "missing" not in item
    assert any("completed by a second AI request" in n for n in item["notes"])


def test_groq_400_schema_rejection_is_retried_not_fatal():
    calls = []

    def answer(prompt, n):
        calls.append(n)
        if n == 1:
            return PermanentError(GROQ_400, "groq", 400)
        return fake_extract(part(prompt))
    c = make("Clips must be no longer than 60 seconds.\nDo not use clips that show betting.\n")
    doc = cr.analyze(c["id"], generate=FakeAI(answer))
    assert len(calls) == 2
    assert any("could not be used" in w and "does not match" in w
               for w in doc["analysis"]["warnings"])
    assert {r["category"] for r in doc["requirements"]} >= {"discovery.max_duration",
                                                             "restrictions.prohibited"}


def test_other_permanent_errors_still_stop_with_a_readable_message():
    c = make("Clips must be no longer than 60 seconds.\n")
    err = PermanentError("Groq refused the request (HTTP 404): model not found", "groq", 404)
    with pytest.raises(cr.AnalysisFailed, match="refused the request") as info:
        cr.analyze(c["id"], generate=FakeAI(lambda p, n: err))
    assert "Nothing was changed" in str(info.value)
    assert cr.state(c["id"])["status"] == "not_analyzed"


# ------------------------------------------------------- item validation

def test_missing_only_verification():
    item = cr.clean_item({k: v for k, v in full("Do not swear.").items() if k != "verification"},
                         {"id": "brief", "name": "b", "text": "Do not swear.\n"})
    assert item["missing"] == ["verification"] and item["verification"] == "manual"
    assert item["status"] == "requires_clarification"
    assert any("Verification was missing" in n for n in item["notes"])


def test_missing_quotation_is_not_invented():
    raw = {**full("Do not swear."), "quote": ""}
    item = cr.clean_item(raw, {"id": "brief", "name": "b", "text": "Do not swear.\n"})
    assert item["quote"] == "" and item["quote_found"] is False
    assert item["status"] == "requires_clarification"
    assert any("No quotation" in n for n in item["notes"])


@pytest.mark.parametrize("given, expected, flagged", [
    (0.7, 0.7, False), (85, 0.85, False), ("90%", 0.9, False), ("high", 0.85, False),
    ("abc", 0.0, True), (-1, 0.0, True), (250, 0.0, True), (True, 0.0, True),
    (None, 0.0, True), (float("nan"), 0.0, True)])
def test_invalid_confidence_values(given, expected, flagged):
    item = cr.clean_item({**full("Do not swear."), "confidence": given},
                         {"id": "brief", "name": "b", "text": "Do not swear.\n"})
    assert item["confidence"] == expected and 0 <= item["confidence"] <= 1
    assert ("confidence" in item.get("missing", [])) is flagged


@pytest.mark.parametrize("field, value", [("status", "approved"), ("status", "maybe"),
                                          ("verification", "robot"), ("type", "critical")])
def test_invalid_status_and_verification_enums(field, value):
    item = cr.clean_item({**full("Do not swear."), field: value},
                         {"id": "brief", "name": "b", "text": "Do not swear.\n"})
    assert item[field] in {"status": cr.STATUSES, "verification": cr.VERIFICATIONS,
                           "type": cr.TYPES}[field]
    assert field in item["missing"] and item["status"] == "requires_clarification"


def test_invalid_platform_values_are_reported():
    item = cr.clean_item({**full("Do not swear."), "applies_to": ["TT", "Twitter", "MySpace",
                                                                 "all", 5]},
                         {"id": "brief", "name": "b", "text": "Do not swear.\n"})
    assert item["applies_to"] == ["x"]
    assert any("MySpace" in n and "5" in n for n in item["notes"])
    item = cr.clean_item({**full("Do not swear."), "applies_to": "tiktok, instagram"},
                         {"id": "brief", "name": "b", "text": "Do not swear.\n"})
    assert item["applies_to"] == ["tiktok", "instagram"]


def test_unknown_or_missing_category_and_bare_strings():
    src = {"id": "brief", "name": "b", "text": "Do not swear.\n"}
    item = cr.clean_item({**full("Do not swear."), "category": None}, src)
    assert item["category"] == "restrictions.unclassified"
    item = cr.clean_item({**full("Do not swear."), "category": "vibes"}, src)
    assert item["category"] == "restrictions.other" and "category" in item["missing"]
    item = cr.clean_item("Do not swear.", src)
    assert item["status"] == "requires_clarification" and item["quote"] == ""
    with pytest.raises(ValueError):
        cr.clean_item({}, src)


def test_validate_document_refuses_invalid_requirements():
    good = cr.clean_item(full("Do not swear."), {"id": "brief", "name": "b",
                                                 "text": "Do not swear.\n"})
    cr.validate_document({"requirements": [good], "conflicts": []})
    for change in ({"status": "approved"}, {"confidence": 7}, {"applies_to": ["myspace"]},
                   {"category": "x"}, {"id": "nope"}, {"quote_found": "exact", "quote": ""},
                   {"status": "confirmed", "quote_found": False}):
        with pytest.raises(cr.RequirementsError, match="not valid"):
            cr.validate_document({"requirements": [{**good, **change}], "conflicts": []})


# ------------------------------------------------------ malformed / chunks

def test_malformed_json_is_retried():
    def answer(prompt, n):
        if n == 1:
            return InvalidOutput("Groq did not return valid JSON.", "groq")
        return fake_extract(part(prompt))
    doc = cr.analyze(make("Clips must be no longer than 60 seconds.\n")["id"],
                     generate=FakeAI(answer))
    assert doc["requirements"][0]["category"] == "discovery.max_duration"


def test_dense_long_brief_is_split_by_instruction_lines():
    brief = guide(100)
    ai = FakeAI()
    doc = cr.analyze(make(brief)["id"], generate=ai)
    parts = cr.split(brief)
    assert len(ai.prompts) == len(parts) >= 9
    for a, b in parts:
        assert sum(1 for l in brief[a:b].splitlines() if len(l.split()) >= 3) <= cr.MAX_LINES_PER_PART
    quoted = {r["quote"] for r in doc["requirements"]}
    assert all(line in quoted for line in brief.splitlines())


def test_large_docx_with_line_breaks_and_tables_is_read_completely():
    c = make("Clips must be no longer than 60 seconds.\n")
    paragraphs = [f"Rule {i}: do not post clip type number {i} anywhere." for i in range(300)]
    paragraphs[5] = "Tag us:</w:t><w:br/><w:t>IG: @first</w:t><w:br/><w:t>TT: @second"
    data = docx(paragraphs, table=[["Platform", "Handle"], ["YouTube", "@third"]])
    add_doc(c["id"], "guide.docx", data)
    path, _ = campaigns.asset_path(c["id"], campaigns.load(c["id"])["assets"][0]["id"])
    text = cr.extract_text(path, ".docx")
    assert "IG: @first\nTT: @second" in text and "YouTube\t@third" in text
    assert all(f"number {i} anywhere" in text for i in range(300) if i != 5)
    ai = FakeAI()
    doc = cr.analyze(c["id"], generate=ai)
    from_doc = [r for r in doc["requirements"] if r["source"]["name"] == "guide.docx"]
    assert len(from_doc) >= 299 and all(r["quote_found"] for r in from_doc
                                        if r["category"] != "restrictions.unclassified")
    assert len(ai.prompts) <= cr.MAX_PARTS


def test_multiple_reference_documents_keep_their_sources():
    c = make("Clips must be no longer than 60 seconds.\n")
    add_doc(c["id"], "a.docx", docx(["Use the hashtags #FromA in every post."]))
    add_doc(c["id"], "b.docx", docx(["Mention @FromB in every post."]))
    text = "Do not use clips that show betting.\n"
    campaigns.add_asset(c["id"], "c.txt", io.BytesIO(text.encode()), len(text))
    doc = cr.analyze(c["id"], generate=FakeAI())
    by_source = {r["source"]["name"]: r for r in doc["requirements"]}
    assert by_source["a.docx"]["value"] == ["#FromA"]
    assert by_source["b.docx"]["value"] == ["@FromB"]
    assert by_source["c.txt"]["category"] == "restrictions.prohibited"
    assert all(r["quote_found"] == "exact" for r in doc["requirements"])


def test_duplicates_across_chunks_are_merged(monkeypatch):
    monkeypatch.setattr(cr, "MAX_LINES_PER_PART", 2)
    brief = ("Clips must be no longer than 60 seconds.\nDo not use clips that show betting.\n"
             "Some other instruction line here today.\nClips must be no longer than 60 seconds.\n")
    doc = cr.analyze(make(brief)["id"], generate=FakeAI())
    limits = [r for r in doc["requirements"] if r["category"] == "discovery.max_duration"]
    assert len(limits) == 1 and limits[0].get("merged_ids")
    assert not doc["conflicts"]                                         # same value, no conflict


def test_only_the_failed_chunk_is_retried(monkeypatch):
    monkeypatch.setattr(cr, "MAX_LINES_PER_PART", 2)
    brief = ("Clips must be no longer than 60 seconds.\nDo not use clips that show betting.\n"
             "Use the hashtags #SampleTag in every post.\nMention @SampleTeam in every post.\n")
    seen = []

    def answer(prompt, n):
        text = part(prompt)
        seen.append(text)
        if "#SampleTag" in text and seen.count(text) == 1:
            return PermanentError(GROQ_400, "groq", 400)
        return fake_extract(text)
    doc = cr.analyze(make(brief)["id"], generate=FakeAI(answer))
    assert len(seen) == 3                                               # part 2 retried once
    assert seen.count(seen[0]) == 1
    assert {r["category"] for r in doc["requirements"]} >= {
        "discovery.max_duration", "restrictions.prohibited", "publication.hashtags",
        "publication.mentions"}


# ----------------------------------------------------- persistence / flow

def test_approved_requirements_survive_any_later_failure():
    c = make("Clips must be no longer than 60 seconds.\n")
    approved = cr.approve(c["id"], cr.analyze(c["id"], generate=FakeAI())["revision"])
    campaigns.update(c["id"], {**campaigns.load(c["id"]),
                               "brief": "Clips must be no longer than 30 seconds.\n"}, None)
    for failure in (QuotaExhausted("daily tokens used up", "groq"),
                    PermanentError("Groq refused the request (HTTP 401-ish): bad", "groq", 400)):
        with pytest.raises(cr.AnalysisFailed):
            cr.analyze(c["id"], generate=FakeAI(lambda p, n, f=failure: f))
        assert cr.approved_requirements(c["id"]) == approved
        assert cr.state(c["id"])["draft"] is None
    # a format failure produces a reviewable draft, never touching the approval
    doc = cr.analyze(c["id"], generate=FakeAI(lambda p, n: {"garbage": True}))
    assert doc["state"] == "draft" and doc["analysis"]["incomplete_parts"]
    assert cr.approved_requirements(c["id"]) == approved
    with pytest.raises(cr.NeedsConfirmation):
        cr.approve(c["id"], doc["revision"])                            # asks before replacing


def test_incomplete_items_are_never_approved_automatically_then_work_in_phase_12(monkeypatch):
    monkeypatch.setattr(cr, "MAX_LINES_PER_PART", 100)
    lines = guide(5).splitlines()

    def answer(prompt, n):
        items = [full(l) for l in lines[:4]] + [{"category": "restrictions.prohibited",
                                                 "instruction": lines[4]}]
        return {"requirements": items, "conflicts": [], "unclear": []}
    c = make(guide(5))
    doc = cr.analyze(c["id"], generate=FakeAI(answer))
    assert cr.state(c["id"])["status"] == "draft"                       # nothing approved
    assert cr.counts(doc)["requires_clarification"] == 1
    # the user reviews: fixes the incomplete item, then approves
    reqs = []
    for r in doc["requirements"]:
        if r["instruction"] == lines[4]:
            r = {**r, "quote": lines[4], "verification": "manual", "status": "confirmed",
                 "type": "hard"}
        reqs.append(r)
    saved = cr.save_draft(c["id"], reqs, [], doc["revision"])
    fixed = next(r for r in saved["requirements"] if r["instruction"] == lines[4])
    assert fixed["quote_found"] == "exact" and "missing" not in fixed
    approved = cr.approve(c["id"], saved["revision"])
    ctx = campaign_context.load(c["id"])
    assert ctx["source"] == "approved" and len(ctx["requirements"]) == len(approved["requirements"])
    assert "C1 [MUST]" in campaign_context.prompt_block(ctx)


def test_studio_shows_a_readable_error(tmp_path, monkeypatch):
    import threading
    import time
    import urllib.request
    import dashboard
    monkeypatch.setattr(cr, "gateway_generate", FakeAI(
        lambda p, n: PermanentError("Groq refused the request (HTTP 413): too large", "groq", 413)))
    c = make("Clips must be no longer than 60 seconds.\n")
    httpd = dashboard.make_server(tmp_path / "projects", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    try:
        req = urllib.request.Request(base + f"/api/campaigns/{c['id']}/requirements/analyze",
                                     data=b"{}", headers={"X-Chopify-Token": httpd.app.token,
                                                          "Content-Type": "application/json"})
        urllib.request.urlopen(req).read()
        for _ in range(100):
            data = json.load(urllib.request.urlopen(base + f"/api/campaigns/{c['id']}/requirements"))
            if data["job"]["status"] != "running":
                break
            time.sleep(0.05)
        assert data["job"]["status"] == "failed"
        assert data["job"]["error"].startswith("The AI service refused the request")
        assert "Nothing was changed" in data["job"]["error"] and len(data["job"]["error"]) < 400
    finally:
        httpd.shutdown()
        httpd.server_close()
        httpd.app.close()
        thread.join()


def test_internal_items_are_not_flagged_and_non_conflicts_do_not_block():
    brief = "Clips must be no longer than 60 seconds.\nThank you all for joining the campaign today.\n"

    def answer(prompt, n):
        out = fake_extract(part(prompt))
        out["conflicts"] = [{"quotes": ["Clips must be no longer than 60 seconds."],
                             "earlier_ids": [], "reason": "Consistent; no direct conflict."}]
        return out
    c = make(brief)
    doc = cr.analyze(c["id"], generate=FakeAI(answer))
    coverage = [r for r in doc["requirements"] if r["origin"] == "coverage"]
    assert coverage and all("missing" not in r for r in coverage)
    assert doc["conflicts"][0]["resolved"] and "not a real conflict" in doc["conflicts"][0]["resolution"]
    cr.approve(c["id"], doc["revision"])                                # not blocked
