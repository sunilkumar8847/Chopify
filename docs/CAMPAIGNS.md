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

## Brief analysis: how AI output is validated

The AI answers in JSON mode (not Groq's strict mode, which rejects a whole
answer when one item is incomplete). Chopify validates every requirement:
unknown categories, invalid type/verification/status values, missing or
out-of-range confidence, unknown platforms and missing quotations are named on
the item (`missing`, notes) and the item becomes *requires clarification*.
Parts are limited to 12 instruction lines; incomplete items get one targeted
repair request; a part whose answer stays unusable is halved and finally its
lines are listed as *Unclassified instructions*. Drafts are schema-checked
before saving; approvals are never replaced by a failed analysis.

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

## Phase 15: publishing and submission tracking

Each campaign clip has a **Publish** block:

1. **Prepare publishing** drafts the title (the candidate's title), the
   description (the profile's caption template with `{title}`, `{campaign}`,
   `{mentions}`, `{hashtags}`, `{url}`; otherwise the title plus required
   mentions) and the YouTube hashtags. Required mentions and hashtags are
   added where the edit settings put them (description, unless they are
   burned in). A privacy requirement (`public`, `unlisted`, `private`) sets
   the visibility; caption-format requirements are shown as notes. Edit
   anything and **Save metadata**. Nothing is uploaded.
2. Choose the **platform**:
   * **YouTube** - uses the existing OAuth account and upload queue. **Publish
     to YouTube…** asks for confirmation, then queues an approved upload:
     progress, retries, quota waits, cancellation of waiting uploads, and
     resumption after a restart are the queue's own features. The same video
     file can never be uploaded twice (SHA-256), and repeated clicks are
     refused. The published URL (`youtube.com/shorts/<id>`) and time are
     stored. Without a connected channel the block says so and nothing
     starts.
   * **TikTok, Instagram, X** - Chopify has no official API integration, so
     **Prepare export package** writes `campaign_exports/<clip>/<platform>.txt`
     and `.json` (video path, title, caption, hashtags; YouTube's `#Shorts` is
     left out) for manual posting. These are always shown as **manual**.
3. **Record the URL** of a manual post (the host must match the platform).
4. **Campaign submission**: open the campaign URL from the profile, copy
   the published URL, then **Mark submission done**.
5. **External review**: record what the campaign answered - review pending,
   accepted, rejected, changes requested (with a note). Only the user sets
   these; nothing is ever marked accepted automatically.

Tracking (`production/tracking.json`) keeps, per clip: metadata, every
publication (platform, mode `api`/`manual`, upload id, state, URL, time),
submission, review and a history of events. **Publishing history** lists every
clip of the campaign with render, compliance, publication, submission and
review status. Source videos and clips are never deleted after publishing.

Scheduling is **not** offered: Chopify's YouTube integration uploads
immediately (as the chosen visibility); schedule on YouTube Studio if needed.

### API

| Method | Route | Body |
|---|---|---|
| POST | `/api/campaigns/<id>/publish/prepare` | `{project_id, clip, regenerate?}` |
| POST | `/api/campaigns/<id>/publish/metadata` | `{key, metadata, platform?}` |
| POST | `/api/campaigns/<id>/publish/youtube` | `{key, privacy?, confirm: true}` |
| POST | `/api/campaigns/<id>/publish/cancel` / `retry` | `{key}` |
| POST | `/api/campaigns/<id>/publish/export` | `{key, platform}` |
| POST | `/api/campaigns/<id>/publish/record` | `{key, platform, url, published_at?}` |
| POST | `/api/campaigns/<id>/publish/submission` | `{key, status: pending/submitted, note?}` |
| POST | `/api/campaigns/<id>/publish/review` | `{key, status, note?}` |

`key` is `<project_id>/<clip file name>`.

## The complete workflow in Studio

1. **Campaigns → New campaign**: name, URL, platforms, paste the brief,
   upload the logo and reference files; **Save campaign**.
2. **Requirements → Analyze Campaign Brief**; review, fix, resolve
   conflicts; **Approve requirements**.
3. **Production → Add a video** (path or URL) or **link an existing
   project**. Campaign-aware discovery runs; review the ranked candidates
   with their matched/unmet requirements and transcript evidence.
4. **Edit & brand**: check the derived settings (aspect, resolution, logo,
   text) and save; tick candidates → **Render selected for this campaign**.
5. **Run compliance check** on a clip; fix what needs fixing (settings or
   another candidate), render again, check the new clip.
6. **Prepare publishing** → edit → **Publish to YouTube…** or prepare an
   export package for another platform and record its URL.
7. Submit the URL on the campaign's page, **Mark submission done**, and
   later record the review result.

## Known limitations

* **YouTube** uploads need your own Google Cloud OAuth client and a
  connected channel (docs/YOUTUBE.md). Automated tests simulate Google
  (FakeGoogle); a real upload has to be tried with your account.
* **TikTok, Instagram and X** are manual: export package + recorded URL.
  There is no upload API integration and no scraping.
* **Scheduling** is not supported.
* **Campaign submission and review** are manual records: no campaign
  platform API is used.
* **Compliance** content checks use the transcript only; visual content
  (what is on screen, whether the logo covers action) is a manual check.
  OCR may fail to read stylised captions (reported as Unable to Verify).
* **Intro/outro** support is text cards; intro/outro video files are not
  inserted.
* Campaign-aware discovery needs the AI judge (Groq or Ollama); without it
  Chopify falls back to automatic scoring and says so.
