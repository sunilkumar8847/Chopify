# Campaign workflow

Chopify's campaign workflow turns a clipping-campaign brief into finished,
checked and published clips:

**Campaign → Requirements → Discover clips → Edit and brand → Check compliance →
Publish → Track submission**

Everything is in Studio under **Campaigns**. Each campaign has three tabs:
**Profile** (Phase 10), **Requirements** (Phase 11) and **Production**
(Phases 12-15).

## Storage

| What | Where |
|---|---|
| Campaign profile, logo, reference files | `<config>/campaigns/<cmp_id>/` (`%APPDATA%\Chopify`, or `$CHOPIFY_CONFIG`) |
| Requirement drafts, approvals, versions | `<config>/campaigns/<cmp_id>/requirements/` |
| Campaign render settings | `<config>/campaigns/<cmp_id>/production/render.json` |
| Publications and submission tracking | `<config>/campaigns/<cmp_id>/production/tracking.json` |
| Project ↔ campaign link | `project.json` → `"campaign": {"id", "associated_at"}` |
| Campaign candidates | the project's `segments.json` / `selection.json` (`"campaign"` blocks) |
| Campaign clips | the project's `clips/` folder; `<clip>.meta.json` → `"campaign"` |
| Compliance reports | the project's `compliance/<clip>.json` |

Nothing is stored in the repository. Removing a campaign never touches
projects or clips; unlinking a project keeps all of its files.

## Requirements used by later steps

`campaign_context.load()` gives every later step the same view:

* **approved** requirements when they exist (always preferred);
* otherwise, from an unapproved draft, only requirements that are *confirmed*
  and whose quotation was found verbatim - and Studio says so;
* otherwise none: only the profile and an excerpt of the brief.

Nothing is invented. A setting the requirements do not state stays at
Chopify's normal default and is shown as "not specified".

## Phase 12: campaign-aware discovery

Link a video to a campaign on the **Production** tab (add a new file/URL or
link an existing project), then press **Find campaign clips**. Discovery is
the existing Story mode, told about the campaign:

* The AI judge (the configured AI Gateway text route, Groq GPT-OSS-20B by
  default) reads the transcript in parts with a **campaign block**: the
  discovery-relevant requirements (identity, discovery, exclusions,
  prohibited content) with short ids `C1, C2, ...`, importance
  (MUST / prefer / info) and the campaign's clip-length rules.
* Per story it also returns `campaign_score` (0-10), `matched` and `unmet`
  requirement ids, `excluded` and the sentence numbers that are evidence.
* Chopify validates everything: unknown ids are ignored (and noted),
  evidence is the **real transcript sentences inside the clip** that were
  cited (never the AI's wording), timestamps come from the transcript and
  are kept inside the source duration, excluded clips are removed and
  listed, overlapping/repeated stories are removed.
* Ranking: `overall = 0.5 × story score + 0.35 × campaign fit + 0.15 ×
  requirement coverage × 10` (coverage = matched / (matched + unmet)). The
  usual adaptive selection (floor 5.0) then applies.
* Clip length: the stricter of the project's limits and the campaign's
  numeric minimum/maximum duration requirements. Impossible rules (minimum
  above maximum) stop discovery with an explanation, before any AI call.
* Campaign answers are cached separately (keyed on the campaign's
  requirement digest), so normal Story mode results and cache keys are
  unchanged and an unchanged campaign re-uses its answers.
* Without the AI judge, discovery falls back to automatic scoring and says
  so. AI errors (rate limits, quota) are reported as discovery notes.

Each candidate shows title, exact start/end, duration, score and rank,
campaign fit, the explanation, matched and unmet requirements and the
transcript evidence. Tick candidates and press **Render selected for this
campaign**.

### API

| Method | Route | Purpose |
|---|---|---|
| GET | `/api/campaigns/<id>/production` | linked projects, candidates, clips, publications |
| POST | `/api/campaigns/<id>/associate` | `{project_id, link: true/false}` |
| POST | `/api/campaigns/<id>/videos` | `{source}`: new project linked to the campaign, discovery queued |
| POST | `/api/campaigns/<id>/discover` | `{project_id}`: queue campaign-aware discovery |

## Phase 13: editing and branding

The **Edit & brand** panel on the Production tab holds the campaign's render
settings. They are derived from the requirements and can be adjusted; saved
settings are stored per campaign (`production/render.json`, revision
protected; *Use the requirements' defaults* keeps a copy of the old file).

| Setting | Derived from | Default when not specified |
|---|---|---|
| Aspect ratio | `editing.aspect_ratio` (9:16, 16:9, 1:1) | 9:16 |
| Resolution | `editing.resolution` (must match the aspect ratio) | 1080x1920 / 1920x1080 / 1080x1080 |
| Logo on/off | the campaign's logo file (+ `editing.logo`) | on when a logo is uploaded |
| Logo position | `editing.logo_position` ("top left corner", ...) | top-right |
| Logo timing | `editing.logo_duration` (whole clip, or first N seconds) | whole clip |
| Logo size, margin, opacity | - | 18 % of the width, 4 % margin, 100 % |
| Hashtags / mentions | `publication.hashtags/mentions`: burned in only when the requirement says "on screen", "in the video", "overlay", ... | post description |
| On-screen text, intro, outro | user configuration (`editing.intro_outro` is shown, never guessed) | none |

Rendering is the existing pipeline (`projects.run_project` →
`render_clips.render`). A project linked to a campaign renders with:

* the campaign's aspect ratio and resolution (captions scale with the
  height; captions keep the project's caption style and Roman Hinglish
  policy);
* the logo scaled to the chosen width with its **aspect ratio and
  transparency kept** (never stretched, tall logos limited to 30 % of the
  height), placed inside the frame and clear of the 9:16 top bar and bottom
  UI, shown for the whole clip or only the first/last seconds
  (`enable=between(t,…)`);
* on-screen text as extra events in the caption (ASS) file: a banner below a
  top logo (or above the captions), and intro/outro cards. Text is escaped
  for ASS; Unicode is kept.

The campaign settings and the logo's hash are part of the render cache key,
so changing them renders new files and never overwrites earlier clips. Each
campaign clip's `<clip>.meta.json` records the campaign, settings, candidate
(requirements matched, evidence) and the exact logo box and text overlays.
Encodes go to a `_partial-` file; a failed, cancelled or unverifiable
encode removes it, and the original media is never touched. A broken or
missing logo stops the render with a clear message instead of silently
leaving the logo out.

### API

| Method | Route | Purpose |
|---|---|---|
| GET | `/api/campaigns/<id>/render-settings` | settings, derived defaults, notes, sources |
| POST | `/api/campaigns/<id>/render-settings` | `{settings, revision}` or `{reset: true}` |
| POST | `/api/campaigns/<id>/render` | `{project_id, pick: [1, 3]}`: render candidates |

## Phase 14: compliance checker

Every campaign clip on the Production tab has **Run compliance check**. The
check reads the **actual rendered file** and the campaign's requirements
(approved first) and saves a report in the project
(`compliance/<clip>.json`). It informs; nothing is blocked, and it does not
promise acceptance by the campaign platform.

| Requirement | How it is checked | Method shown |
|---|---|---|
| Video/audio integrity | ffprobe streams + a full `ffmpeg -f null` decode (decode errors fail it, even when ffmpeg exits 0) | measured |
| Minimum / maximum duration | ffprobe duration (±0.3 s) | measured |
| Aspect ratio, resolution | ffprobe width/height | measured |
| Logo present / visible time / whole clip | 10 frames compared with the logo image at the box recorded at render time (opaque pixels only) | measured |
| Logo position | measured box, then **Manual Check** (does it cover action?) | measured |
| Captions | subtitle cues + OCR of a caption frame (RapidOCR) | ocr |
| Hashtags / mentions | in the post description (Phase 15 metadata), or read on screen by OCR when they are burned in | metadata / ocr |
| Intro / outro text | rendered overlays + OCR; then **Manual Check** | ocr |
| Content (moments, topic, hook, ...) with verification *AI-assisted* | the AI Gateway reads the clip's own subtitles; a verdict needs a quotation found in that transcript, otherwise it becomes **Unable to Verify**. Reports say "transcript only; the picture was not inspected". | transcript |
| Publication conditions, eligibility, style, copyright, *manual* items | **Manual Check** with the reason - never passed automatically | manual |
| Settings the requirements do not state (duration, aspect, logo, captions, hashtags, mentions) | **Not Specified** | - |

Statuses: **Pass**, **Needs Fix** (always with a recommended fix), **Manual
Check**, **Not Specified**, **Unable to Verify**. Overall: Needs Fix if
anything needs fixing, otherwise "Needs manual checks" if anything is manual
or unverifiable, otherwise Pass. Informational requirements are listed, not
checked.

A report is tied to the clip's SHA-256, the requirement digest and the post
description; when any of them changes the report is shown as **out of date**
with the reason. Fix → render again (a new file) → check the new clip. AI
answers are cached per clip and requirement set; AI failures (quota,
connection, malformed answers) give Unable to Verify with the reason.

### API

| Method | Route | Purpose |
|---|---|---|
| POST | `/api/campaigns/<id>/compliance` | `{project_id, clip}`: start a check (background) |
| GET | `/api/campaigns/<id>/production` | includes each clip's report, stale flag and running check |
