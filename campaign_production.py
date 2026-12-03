"""Campaign production workspace (Phases 12-15): one campaign's videos.

Ties a campaign to real Chopify projects: which projects (source videos) are
linked to it, their campaign-aware candidates (Phase 12), the campaign clips
rendered from them (Phase 13), compliance reports (Phase 14) and
publications/submissions (Phase 15). Project data stays in the project
folders; campaign-level settings and tracking live in the campaign folder.
"""
import json
import time
from pathlib import Path

import campaigns
import projects


def _read(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def linked_projects(root, campaign_id):
    out = []
    for file in Path(root).glob("*/project.json"):
        state = _read(file) or {}
        if (state.get("campaign") or {}).get("id") == campaign_id:
            out.append((file.parent, state))
    return sorted(out, key=lambda x: -(x[1].get("created") or 0))


def candidates(path, campaign_id):
    """Campaign candidates of one project, ranked (best first)."""
    selection = _read(path / "selection.json", {}) or {}
    segments = _read(path / "segments.json", []) or []
    fresh = (selection.get("campaign") or {}).get("id") == campaign_id
    # Numbers are positions in segments.json: what render "pick" uses.
    ordered = sorted(enumerate(segments, 1), key=lambda x: -(x[1].get("overall") or 0))
    out = []
    for number, seg in ordered:
        fit = seg.get("campaign") or {}
        out.append({"number": number, "rank": seg.get("rank"), "title": seg.get("hook"),
                    "start": seg.get("start"), "end": seg.get("end"),
                    "duration": round(float(seg.get("end", 0)) - float(seg.get("start", 0)), 2),
                    "score": seg.get("overall"), "story_score": fit.get("story_score"),
                    "relevance": fit.get("relevance"), "coverage": fit.get("coverage"),
                    "explanation": fit.get("explanation") or seg.get("reason"),
                    "matched": fit.get("matched") or [], "unmet": fit.get("unmet") or [],
                    "evidence": fit.get("evidence") or [], "notes": fit.get("notes") or [],
                    "campaign": bool(fit) and fit.get("campaign_id") == campaign_id,
                    # minimum-three policy: a lower-confidence suggestion
                    "fallback": bool(seg.get("fallback")),
                    "hook_line": (seg.get("story") or {}).get("hook_line")})
    return {"campaign_selection": fresh, "selection": {
        k: selection.get(k) for k in ("mode", "candidates", "passing", "threshold", "warnings",
                                      "min_len", "max_len", "source_duration")},
            "campaign_info": selection.get("campaign"), "items": out}


def campaign_clips(path, campaign_id):
    """Final clips of a project rendered for this campaign (Phase 13 meta)."""
    out = []
    for meta_file in sorted((path / "clips").glob("*.meta.json")):
        if meta_file.name.startswith("_"):
            continue
        meta = _read(meta_file, {}) or {}
        info = meta.get("campaign") or {}
        clip = meta_file.with_name(meta_file.name[:-len(".meta.json")] + ".mp4")
        if info.get("campaign_id") != campaign_id or not clip.is_file():
            continue
        out.append({"name": clip.name, "path": str(clip), "meta": meta,
                    "size": clip.stat().st_size, "modified": clip.stat().st_mtime})
    return out


def publication_for(uploads, clip_path, tracking=None):
    """The post metadata prepared for a clip: Phase 15 tracking first, then the
    existing YouTube upload queue. None when nothing was prepared yet."""
    if tracking:
        meta = tracking.get("metadata")
        if meta:
            return {"metadata": meta}
    for entry in uploads or []:
        if entry.get("file") == str(clip_path) and entry.get("state") != "cancelled":
            return {"metadata": entry.get("metadata") or {}}
    return None


def compliance_summary(root, campaign_id, project_id, clip, publication=None):
    import campaign_compliance
    report = campaign_compliance.report(root, campaign_id, project_id, clip["name"],
                                        publication)
    return {"report": report, "job": campaign_compliance.job(project_id, clip["name"])}


def project_summary(root, path, state, campaign_id, busy=False, uploads=None,
                    tracking=None):
    title = state.get("title") or (state.get("source_meta") or {}).get("title") \
        or Path(str(state.get("source", ""))).name
    return {"id": state["id"], "title": title, "source": state.get("source"),
            "status": state.get("status"), "stage": state.get("stage"),
            "progress": state.get("progress"), "error": state.get("error"),
            "busy": busy, "associated_at": (state.get("campaign") or {}).get("associated_at"),
            "candidates": candidates(path, campaign_id),
            "clips": [_clip_view(root, campaign_id, state["id"], c, uploads, tracking)
                      for c in campaign_clips(path, campaign_id)]}


def _clip_view(root, campaign_id, project_id, c, uploads, tracking):
    record = (tracking or {}).get(f"{project_id}/{c['name']}")
    publication = publication_for(uploads, c["path"], record)
    view = {k: c[k] for k in ("name", "size", "modified")}
    view.update(duration=(c["meta"].get("render") or {}).get("verified", {}).get("duration"),
                start=c["meta"].get("start"), end=c["meta"].get("end"),
                title=c["meta"].get("title"), campaign=c["meta"].get("campaign"),
                compliance=compliance_summary(root, campaign_id, project_id, c, publication))
    if record:
        import campaign_publish
        view["tracking"] = {**record, "stage": campaign_publish.stage(
            record, view["compliance"]["report"], True)}
    else:
        view["tracking"] = None
    return view


def state(root, campaign_id, busy=lambda project_id: False, uploads=None, tracking=None):
    import campaign_context
    ctx = campaign_context.load(campaign_id)
    others = []
    for file in Path(root).glob("*/project.json"):
        s = _read(file) or {}
        link = (s.get("campaign") or {}).get("id")
        if s.get("id") and link != campaign_id:
            others.append({"id": s["id"], "title": s.get("title") or Path(str(s.get("source", ""))).name,
                           "linked_to": link, "created": s.get("created")})
    return {"campaign": campaign_context.summary(ctx),
            "duration_limits": campaign_context.duration_limits(ctx),
            "projects": [project_summary(root, p, s, campaign_id, busy(s["id"]), uploads,
                                         tracking)
                         for p, s in linked_projects(root, campaign_id)],
            "other_projects": sorted(others, key=lambda x: -(x.get("created") or 0))[:100],
            "generated": time.time()}


def associate(root, project_id, campaign_id, link=True):
    path = projects.project_path(root, project_id)
    campaigns.load(campaign_id)
    state = projects.read_project(path)
    current = (state.get("campaign") or {}).get("id")
    if link:
        return projects.set_campaign(path, campaign_id)
    if current != campaign_id:
        raise campaigns.CampaignError("This project is not linked to this campaign.")
    return projects.set_campaign(path, None)
