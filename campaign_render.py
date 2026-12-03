"""Campaign editing and branding settings (Phase 13).

Settings are *derived* from the campaign's requirements (approved first, see
campaign_context) and can be adjusted by the user; adjustments are stored in
``<campaign>/production/render.json`` (atomic, revision-protected). Rendering
itself is the existing pipeline (projects.run_project -> render_clips.render):
this module only turns settings into render arguments.

What is derived, and from which category:
  aspect / resolution      editing.aspect_ratio / editing.resolution
  logo on, position, time  campaign logo + editing.logo, editing.logo_position,
                           editing.logo_duration
  hashtags / mentions      publication.hashtags / publication.mentions -> in
                           the post description, or burned in when the
                           requirement says "on screen" / "in the video" ...
  intro / outro text       editing.intro_outro is reported; the text itself is
                           user configuration (it is never guessed)
Anything not stated keeps Chopify's default and is reported as unspecified.
"""
import copy
import hashlib
import json
import re
import time

import campaign_context
import campaigns

ASPECTS = {"9:16": (1080, 1920), "16:9": (1920, 1080), "1:1": (1080, 1080)}
POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right", "top-center",
             "bottom-center")
TIMINGS = ("whole", "start", "end")
PLACES = ("description", "video")
BANNER_POSITIONS = ("top", "bottom")
ON_SCREEN = re.compile(r"on[- ]screen|in the video|on the video|overlay|burn|watermark|"
                       r"visible in|in-video|text on", re.I)
DEFAULTS = {
    "aspect": "9:16", "resolution": None,
    "logo": {"enabled": True, "position": "top-right", "width_pct": 18, "margin_pct": 4,
             "timing": "whole", "seconds": 5, "opacity": 100},
    "text": {"hashtags_in": "description", "mentions_in": "description",
             "banner": "", "banner_position": "top", "intro_text": "", "intro_seconds": 3,
             "outro_text": "", "outro_seconds": 3},
}
SETTINGS_VERSION = 1


class RenderSettingsError(campaigns.CampaignError):
    pass


def _path(campaign_id):
    return campaigns._folder(campaign_id) / "production" / "render.json"


def _position(text):
    t = str(text).lower()
    vertical = "top" if re.search(r"\b(top|upper)\b", t) else "bottom" if re.search(
        r"\b(bottom|lower)\b", t) else None
    side = "left" if "left" in t else "right" if "right" in t else "center" if re.search(
        r"\b(center|centre|middle)\b", t) else None
    if vertical and side:
        return f"{vertical}-{side}"
    if vertical:
        return f"{vertical}-right" if "corner" in t else f"{vertical}-center"
    return None


def derive(ctx):
    """(settings, notes, sources) from the campaign's requirements and profile."""
    s = copy.deepcopy(DEFAULTS)
    notes, sources = [], {}

    def first(category):
        items = campaign_context.by_category(ctx, category)
        return items[0] if items else None

    r = first("editing.aspect_ratio")
    if r:
        # The value, else the instruction: a value copied from an instruction
        # that states no ratio (the editor's "New requirement") is not a
        # ratio. The stored requirement itself is never changed here.
        import campaign_requirements
        ratio = (campaign_requirements.aspect_ratio(r["value"])
                 or campaign_requirements.aspect_ratio(r["instruction"]))
        if ratio in ASPECTS:
            s["aspect"] = ratio
            sources["aspect"] = r["instruction"]
        elif ratio:
            notes.append(f"Aspect ratio '{ratio}' is not one Chopify renders (9:16, 16:9, "
                         "1:1); 9:16 is used. Choose one below.")
        else:
            notes.append(f"The aspect-ratio requirement \"{str(r['instruction'])[:80]}\" states "
                         "no ratio (9:16, 16:9 or 1:1); 9:16 is used. Edit the requirement "
                         "in Requirements or choose one below.")
    r = first("editing.resolution")
    if r:
        m = re.fullmatch(r"(\d{3,4})x(\d{3,4})", str(r["value"]))
        if m and _same_ratio((int(m[1]), int(m[2])), ASPECTS[s["aspect"]]):
            s["resolution"] = f"{m[1]}x{m[2]}"
            sources["resolution"] = r["instruction"]
        else:
            notes.append(f"Resolution '{r['value']}' does not match the {s['aspect']} frame; "
                         "the standard size is used. Adjust it below if needed.")
    logo = ctx["campaign"].get("logo")
    wants = first("editing.logo")
    if not logo:
        s["logo"]["enabled"] = False
        if wants:
            notes.append("The requirements ask for a logo but the campaign has no logo file. "
                         "Upload one on the Profile tab.")
    elif wants:
        sources["logo"] = wants["instruction"]
    r = first("editing.logo_position")
    if r:
        pos = _position(f"{r['value']} {r['instruction']}")
        if pos:
            s["logo"]["position"] = pos
            sources["logo.position"] = r["instruction"]
        else:
            notes.append(f"Logo position could not be read from \"{r['instruction']}\"; set "
                         "it below.")
    r = first("editing.logo_duration")
    if r:
        sources["logo.timing"] = r["instruction"]
        if isinstance(r["value"], (int, float)):
            s["logo"].update(timing="start", seconds=max(1, min(60, int(r["value"]))))
        elif re.search(r"whole|entire|throughout|all|full|always", str(r["value"]) + " "
                       + r["instruction"], re.I):
            s["logo"]["timing"] = "whole"
        else:
            notes.append(f"Logo timing \"{r['instruction']}\" was not understood; the logo is "
                         "shown for the whole clip. Adjust it below.")
    for kind, category in (("hashtags", "publication.hashtags"),
                           ("mentions", "publication.mentions")):
        items = campaign_context.by_category(ctx, category)
        if any(ON_SCREEN.search(i["instruction"]) for i in items):
            s["text"][f"{kind}_in"] = "video"
            sources[f"text.{kind}_in"] = next(i["instruction"] for i in items
                                              if ON_SCREEN.search(i["instruction"]))
    if "video" in (s["text"]["hashtags_in"], s["text"]["mentions_in"]):
        s["text"]["banner"] = " ".join(required_text(ctx, video_only=s["text"]))[:200]
    for r in campaign_context.by_category(ctx, "editing.intro_outro"):
        notes.append(f"Intro/outro requirement: \"{r['instruction']}\". Set the intro or outro "
                     "text below; Chopify does not guess it.")
    for r in campaign_context.by_category(ctx, "editing.style"):
        notes.append(f"Editing style requirement (check manually): \"{r['instruction']}\".")
    for r in campaign_context.by_category(ctx, "editing.branding"):
        notes.append(f"Branding requirement (check manually): \"{r['instruction']}\".")
    return s, notes, sources


def _same_ratio(a, b):
    return abs(a[0] / a[1] - b[0] / b[1]) < 0.01


def required_text(ctx, video_only=None):
    """Required mentions then hashtags (exactly as written in the requirements)."""
    out = []
    for kind, category in (("mentions", "publication.mentions"),
                           ("hashtags", "publication.hashtags")):
        if video_only is not None and video_only.get(f"{kind}_in") != "video":
            continue
        for r in campaign_context.by_category(ctx, category, "youtube"):
            values = r["value"] if isinstance(r["value"], list) else [r["value"]]
            for v in values:
                v = str(v).strip()
                if v and v.lower() not in {x.lower() for x in out}:
                    out.append(v)
    return out


def _clean_text(value, field, limit=200):
    value = str(value or "")
    if len(value) > limit:
        raise RenderSettingsError(f"{field} is too long (at most {limit} characters).")
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f]", value):
        raise RenderSettingsError(f"{field} contains control characters.")
    return value.replace("\r", "").strip()


def _number(value, field, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise RenderSettingsError(f"{field} must be a number from {low} to {high}.")
    return int(value)


def validate(raw):
    if not isinstance(raw, dict):
        raise RenderSettingsError("Settings must be an object.")
    s = copy.deepcopy(DEFAULTS)
    aspect = raw.get("aspect", s["aspect"])
    if aspect not in ASPECTS:
        raise RenderSettingsError("Aspect ratio must be 9:16, 16:9 or 1:1.")
    s["aspect"] = aspect
    res = raw.get("resolution")
    if res:
        m = re.fullmatch(r"(\d{3,4})x(\d{3,4})", str(res))
        if not m:
            raise RenderSettingsError("Resolution must look like 1080x1920.")
        w, h = int(m[1]), int(m[2])
        if not (360 <= min(w, h) and max(w, h) <= 3840) or w % 2 or h % 2:
            raise RenderSettingsError("Resolution must be even and between 360 and 3840 px.")
        if not _same_ratio((w, h), ASPECTS[aspect]):
            raise RenderSettingsError(f"{w}x{h} is not a {aspect} frame.")
        s["resolution"] = f"{w}x{h}"
    logo = raw.get("logo") or {}
    if not isinstance(logo, dict):
        raise RenderSettingsError("Logo settings must be an object.")
    s["logo"]["enabled"] = logo.get("enabled", True) is not False
    if logo.get("position", "top-right") not in POSITIONS:
        raise RenderSettingsError(f"Logo position must be one of: {', '.join(POSITIONS)}.")
    s["logo"]["position"] = logo.get("position", "top-right")
    if logo.get("timing", "whole") not in TIMINGS:
        raise RenderSettingsError("Logo timing must be whole, start or end.")
    s["logo"]["timing"] = logo.get("timing", "whole")
    s["logo"]["width_pct"] = _number(logo.get("width_pct", 18), "Logo width", 5, 40)
    s["logo"]["margin_pct"] = _number(logo.get("margin_pct", 4), "Logo margin", 0, 15)
    s["logo"]["seconds"] = _number(logo.get("seconds", 5), "Logo seconds", 1, 120)
    s["logo"]["opacity"] = _number(logo.get("opacity", 100), "Logo opacity", 10, 100)
    text = raw.get("text") or {}
    if not isinstance(text, dict):
        raise RenderSettingsError("Text settings must be an object.")
    for key in ("hashtags_in", "mentions_in"):
        if text.get(key, "description") not in PLACES:
            raise RenderSettingsError(f"{key} must be description or video.")
        s["text"][key] = text.get(key, "description")
    if text.get("banner_position", "top") not in BANNER_POSITIONS:
        raise RenderSettingsError("Banner position must be top or bottom.")
    s["text"]["banner_position"] = text.get("banner_position", "top")
    for key, label in (("banner", "On-screen text"), ("intro_text", "Intro text"),
                       ("outro_text", "Outro text")):
        s["text"][key] = _clean_text(text.get(key), label)
    for key in ("intro_seconds", "outro_seconds"):
        s["text"][key] = _number(text.get(key, 3), key.replace("_", " ").title(), 1, 15)
    return s


def load(campaign_id):
    """{"settings", "derived", "notes", "sources", "saved", "revision"}."""
    ctx = campaign_context.load(campaign_id)
    derived, notes, sources = derive(ctx)
    stored = campaign_context.cr._read(_path(campaign_id)) if _path(campaign_id).exists() else None
    if stored:
        try:
            settings = validate(stored["settings"])
        except RenderSettingsError as exc:
            notes.append(f"Saved settings were invalid ({exc}); the derived settings are used.")
            settings, stored = derived, None
    else:
        settings = derived
    if settings["logo"]["enabled"] and not ctx["campaign"].get("logo"):
        notes.append("Logo is switched on but the campaign has no logo; clips render "
                     "without one until a logo is uploaded.")
    return {"settings": settings, "derived": derived, "notes": notes, "sources": sources,
            "saved": bool(stored), "revision": stored["revision"] if stored else 0,
            "requirements_source": ctx["source"], "logo": ctx["campaign"].get("logo"),
            "required_text": required_text(ctx)}


def save(campaign_id, settings, revision):
    clean = validate(settings)
    with campaigns._lock:
        path = _path(campaign_id)
        stored = campaign_context.cr._read(path) if path.exists() else None
        current = stored["revision"] if stored else 0
        if revision is None or int(revision) != int(current):
            raise campaigns.Conflict("The render settings were changed elsewhere. Reload them "
                                     "and apply your changes again.")
        data = {"version": SETTINGS_VERSION, "settings": clean, "revision": current + 1,
                "updated": time.time()}
        campaigns._write_json(path, data)
    return load(campaign_id)


def reset(campaign_id):
    with campaigns._lock:
        path = _path(campaign_id)
        if path.exists():
            stored = campaign_context.cr._read(path)
            campaigns._write_json(path.with_name(f"render-{int(time.time())}.old.json"), stored)
            path.unlink()
    return load(campaign_id)


def digest(settings):
    return hashlib.sha256(json.dumps(settings, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def render_plan(campaign_id):
    """What projects.run_project needs to render campaign clips.

    Raises RenderSettingsError for a broken logo instead of silently leaving it out."""
    info = load(campaign_id)
    s = info["settings"]
    plan = {"aspect": s["aspect"], "settings": s, "digest": digest(s), "logo": None,
            "overlays": [], "size": None, "campaign_id": campaign_id,
            "requirements_source": info["requirements_source"]}
    if s["resolution"]:
        w, h = s["resolution"].split("x")
        plan["size"] = (int(w), int(h))
    if s["logo"]["enabled"] and info["logo"]:
        try:
            path, record = campaigns.asset_path(campaign_id, info["logo"])
        except campaigns.CampaignError as exc:
            raise RenderSettingsError(f"The campaign logo cannot be used: {exc}") from exc
        if record["kind"] != "image":
            raise RenderSettingsError("The campaign logo is not an image.")
        plan["logo"] = {"path": str(path), "sha256": record["sha256"], **s["logo"]}
    t = s["text"]
    if t["banner"]:
        plan["overlays"].append({"text": t["banner"], "position": t["banner_position"],
                                 "start": 0, "end": None, "kind": "banner"})
    if t["intro_text"]:
        plan["overlays"].append({"text": t["intro_text"], "position": "center", "start": 0,
                                 "end": t["intro_seconds"], "kind": "intro"})
    if t["outro_text"]:
        plan["overlays"].append({"text": t["outro_text"], "position": "center",
                                 "start": -t["outro_seconds"], "end": None, "kind": "outro"})
    return plan
