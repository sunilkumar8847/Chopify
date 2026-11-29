"""The campaign as later phases see it (Phases 12-15).

``load`` returns the campaign profile together with the requirements that may
be used, and says where they came from:

* ``approved``  - the approved requirements (Phase 11). Always preferred.
* ``draft``     - no approval yet: only draft items that are *confirmed* and
                  whose quotation was found verbatim in the brief are used,
                  and every consumer is told they are unapproved.
* ``none``      - not analysed: no requirements; only the profile's explicit
                  fields (and a short excerpt of the original brief, for
                  discovery context) are available.

Nothing here invents a requirement: values come from the requirement
documents or the profile the user filled in.
"""
import hashlib
import json

import campaign_requirements as cr
import campaigns

# Categories that matter when choosing moments from a video.
DISCOVERY_CATEGORIES = (
    "identity.objective", "identity.audience", "identity.content_types", "identity.sources",
    "identity.restricted_content", "discovery.required_moments", "discovery.storytelling",
    "discovery.hook", "discovery.structure", "discovery.emotion", "discovery.exclusions",
    "restrictions.prohibited", "restrictions.other")
EXCLUSION_CATEGORIES = ("identity.restricted_content", "discovery.exclusions",
                        "restrictions.prohibited")
BRIEF_EXCERPT = 1200
PROMPT_CHARS = 1800


class CampaignContextError(campaigns.CampaignError):
    pass


def load(campaign_id):
    campaign = campaigns.load(campaign_id)
    approved = cr.approved_requirements(campaign_id)
    notes = []
    if approved:
        reqs, source, version = approved["requirements"], "approved", approved["approved_version"]
        if approved["analysis"].get("brief_sha") != cr._sha(campaign["brief"]):
            notes.append("The brief changed after these requirements were approved.")
    else:
        draft = cr._read(cr._dir(campaign_id) / "draft.json")
        if draft:
            reqs = [r for r in draft["requirements"] if r["status"] == "confirmed"
                    and (r["quote_found"] or r["origin"] == "user")]
            source, version = "draft", f"draft-{draft['revision']}"
            notes.append("The requirements are not approved yet: only confirmed draft "
                         f"requirements with a verified quotation are used ({len(reqs)} of "
                         f"{len(draft['requirements'])}). Approve them in Requirements.")
        else:
            reqs, source, version = [], "none", None
            notes.append("This campaign's brief has not been analysed, so no requirements "
                         "are used - only the profile and an excerpt of the brief.")
    ctx = {"id": campaign["id"], "name": campaign["name"], "campaign": campaign,
           "requirements": reqs, "source": source, "version": version, "notes": notes,
           "brief_excerpt": campaign["brief"][:BRIEF_EXCERPT]}
    ctx["digest"] = digest(ctx)
    return ctx


def digest(ctx):
    reqs = [(r["id"], r["category"], r["value"], r["type"], r["applies_to"], r["instruction"])
            for r in ctx["requirements"]]
    data = [ctx["id"], ctx["source"], ctx["version"], reqs,
            ctx["brief_excerpt"] if ctx["source"] == "none" else None,
            ctx["campaign"]["platforms"]]
    return hashlib.sha256(json.dumps(data, default=str).encode("utf-8")).hexdigest()[:24]


def applies(req, platform="youtube"):
    return not req.get("applies_to") or platform in req["applies_to"]


def by_category(ctx, category, platform=None):
    return [r for r in ctx["requirements"] if r["category"] == category
            and (platform is None or applies(r, platform))]


def duration_limits(ctx, platform=None):
    """(min seconds or None, max seconds or None) from numeric requirements."""
    def numbers(category):
        # A percentage or engagement target filed as a duration is never seconds.
        return [float(r["value"]) for r in by_category(ctx, category, platform)
                if isinstance(r["value"], (int, float)) and not isinstance(r["value"], bool)
                and r["type"] != "info" and not cr.not_a_duration(r)]
    lows, highs = numbers("discovery.min_duration"), numbers("discovery.max_duration")
    return (max(lows) if lows else None), (min(highs) if highs else None)


def discovery_requirements(ctx):
    """[(short id, requirement)] for the discovery prompt (C1, C2, ...)."""
    picked = [r for r in ctx["requirements"] if r["category"] in DISCOVERY_CATEGORIES]
    return [(f"C{n}", r) for n, r in enumerate(picked, 1)]


def prompt_block(ctx):
    """Campaign section of the discovery prompt (bounded for the token limit)."""
    lines = [f"CAMPAIGN: {ctx['name']}"]
    reqs = discovery_requirements(ctx)
    if reqs:
        lines.append("Campaign requirements for choosing clips (id, importance, category, "
                     "requirement):")
        used = 0
        for short, r in reqs:
            kind = {"hard": "MUST", "soft": "prefer", "info": "info"}[r["type"]]
            line = f"{short} [{kind}] {r['category'].split('.', 1)[1]}: {r['instruction'][:220]}"
            if used + len(line) > PROMPT_CHARS:
                lines.append(f"(further requirements omitted for length: {len(reqs) - int(short[1:]) + 1})")
                break
            lines.append(line)
            used += len(line)
        low, high = duration_limits(ctx)
        if low or high:
            lines.append(f"Clip length: {f'at least {low:g} s' if low else ''}"
                         f"{' and ' if low and high else ''}{f'at most {high:g} s' if high else ''}.")
    else:
        lines.append("No analysed requirements are available. Use only this excerpt of "
                     "the campaign brief; do not assume anything it does not say:")
        lines.append(ctx["brief_excerpt"].strip() or "(the brief is empty)")
    return "\n".join(lines)


def requirement_map(ctx):
    return dict(discovery_requirements(ctx))


def summary(ctx):
    return {"id": ctx["id"], "name": ctx["name"], "requirements_source": ctx["source"],
            "requirements_version": ctx["version"], "requirements": len(ctx["requirements"]),
            "notes": ctx["notes"]}
