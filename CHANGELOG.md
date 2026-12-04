# Changelog

All notable changes to Chopify will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Gaming Shorts: the streamer and the gameplay never overlap
- Auto-framed gaming clips with a webcam (framing mode "facecam") cut a box
  around the face (4x the face width, forced to the top panel's shape), so the
  webcam was zoomed in and its edges were cut off, and the gameplay below was
  a centred crop that still contained part of the webcam - a slice of the
  streamer showed again at the side of the gameplay. These clips now use the
  same compositor as the streamer layout.
- Streamer layout compositor (`render_clips._stream_graph`): the top panel
  shows the whole detected webcam region, fitted (aspect kept, nothing
  cropped, no zoom into the face) on a dark background - no blurred copy of
  the streamer behind it. The gameplay panel is filled by a crop taken only
  from the part of the frame beside, above or below the webcam
  (`gamelayout.gameplay_area`), so no webcam pixel reaches it and nothing is
  painted over (the mirrored-blur patch is gone); subject tracking moves the
  crop only inside that area. Uncertain tracking stretches hold the crop
  instead of switching to the whole frame. Full-screen camera shots show the
  whole camera frame on top and a dark gameplay panel.
- Default split 38 % streamer / 62 % gameplay (1080x730 + 1080x1190); the
  existing "Facecam share of height" setting still changes it.
- Webcam detection: a border is also searched further out (and, for a box
  guessed from the face alone, further in) when none is found near the guess,
  and the webcam box gets a 1 % safety margin, so a moving streamer or a
  face-only guess no longer cuts the webcam.

### Shorts play whole in Studio; Campaigns guide Profile -> Requirements -> Production
- Studio player: a 9:16 clip was shown zoomed in - the video element took its
  height from its width (`height: 100%` did not resolve in the 16:9 stage), so
  a portrait clip was taller than the stage and the stage cut off its top and
  bottom. The video now fills the stage box exactly with `object-fit:
  contain`, centred on a dark background; portrait and square clips get a
  taller stage (never taller than the viewport), 16:9 clips keep the full
  width. `playsinline` keeps mobile playback in the page; the native
  controls are unchanged. Clip thumbnails (Studio, Campaign production, Share)
  show the whole frame too. Rendered files are never changed.
- Campaigns work as numbered steps: a check marks a completed step, the next
  step is outlined, and a line says what is left. Saving a profile that now
  has a name, brief and platform opens Requirements; approving the
  requirements opens Production. A failed or incomplete save stays on the
  step with the error (an incomplete profile is still saved), typing never
  moves you, re-saving a completed step does not redirect, and Save/Approve
  run once per click. Opening a campaign shows its next incomplete step; every
  step stays one click away.

### At least three candidate clips, and campaign videos open their project
- Minimum-three policy (`minimum_clips.py`): when the AI judge accepts fewer
  than three clips - or none, or does not answer - the best remaining distinct
  candidates are added as **Lower confidence** suggestions: first the moments
  the judge scored below the threshold, then the rule-scored windows Chopify
  already found from the transcript, audio and visual signals, then shorter
  sentence windows. No AI model is called again. Scores are never changed (a
  4.2 stays 4.2); suggestions are distinct (at most 30% overlap, no repeated
  text), spread over the video, inside the clip length limits, never mostly
  silence or a break screen. A video that cannot give three valid clips says
  why instead of inventing clips. Studio shows "No high-confidence moments
  found. Showing the 3 best available clips instead." A cached selection made
  before this change gets the suggestions on the next Find clips without
  selecting again. The policy is applied once per selection
  (`minimum_policy` in `selection.json`): clips you delete or edit afterwards
  are never topped up again, Export never changes the clip list (a picked
  clip number is always your clip), existing clips keep their rank, and
  moments the campaign excludes are never suggested. The command line
  (`score_clips.py`) is unchanged.
- Campaigns > Production > "Add and find campaign clips" now opens the new
  project in Clip Studio using the ID the server returned. The button is
  disabled with "Adding video..." while the request runs, a second click never
  creates a second project, a retry of a request that already succeeded
  returns the same project, and a failure keeps you on the campaign with the
  server's error.
- Campaign aspect ratio: a requirement without a ratio (the editor's "New
  requirement" placeholder had been copied into the value) is no longer read
  as an aspect ratio; the ratio is read from the value or the instruction,
  "vertical/portrait", "square" and "landscape" are understood, and the stored
  requirement is never rewritten.

### Studio redesign (minimal dark design system)
- One design system in `assets/studio/style.css`, after the reference designs
  (Share Center, Clip Studio, Navigation, visual identity): navy-slate
  surfaces, one violet accent, thin borders instead of shadows, small radii
  (4-10 px), semantic status colours, platform colours only to identify
  YouTube, Instagram, TikTok and X. No new dependencies; vanilla HTML, CSS and
  JavaScript as before.
- Shell: an icon rail with short labels, a breadcrumb top bar with New project,
  a projects panel beside the rail in Clip Studio on wide screens, an icon-only
  rail on tablets and a bottom tab bar on phones.
- Home: a prompt-style import box (sources, format, Check source, Find clips)
  and recent projects as thumbnail cards.
- Projects: grid of thumbnail cards or the detailed table (Grid | List),
  search, status filter and sort in the page. Thumbnails: YouTube projects
  whose details Chopify already read show the video's thumbnail from YouTube's
  image server (as Discover does); other projects show their initial.
- Clip Studio: candidate cards with score pills, a sticky selection bar,
  rendered clips with their poster and compact actions.
- Share & Export: clip thumbnails, the four destinations side by side with a
  platform line, post text beside the per-clip status; every publishing state
  has its own look (a TikTok draft never looks published).
- Settings: one section at a time with grouped side navigation and deep links
  (`#settings/<section>`); Processing defaults save through the existing
  automation settings. No setting was removed.
- Browser tests: `tests/test_ui_redesign_browser.py`.

### Publishing to Instagram, TikTok and X (official APIs)
- `publishing/` package: one adapter per platform behind a common interface,
  one persistent job queue and one encrypted credential vault (DPAPI, like the
  YouTube sign-in). docs/PUBLISHING.md has the capability matrix and setup.
- YouTube: publishing jobs go through the existing upload queue (approve with
  the Publish confirmation; resumable upload, quota and daily limit as before).
- Instagram (Instagram API with Instagram Login): OAuth or a dashboard token,
  professional accounts only; the clip is hosted temporarily on your own
  S3-compatible bucket (presigned AWS SigV4 link, deleted after processing),
  then Reels container → status → media_publish → permalink. The 24-hour
  publishing limit is checked first. A lost publish answer is resolved from
  the container status, never by publishing again.
- TikTok (Content Posting API): Login Kit with PKCE; draft upload to the
  creator's inbox (`video.upload`), shown as "Draft uploaded to TikTok,
  awaiting user completion" until TikTok reports the post. Direct Post is
  implemented with TikTok's UX rules but disabled: TikTok's guidelines exclude
  tools for posting to your own or your team's accounts; it can be enabled only
  for an audited public app.
- X (API v2): OAuth 2.0 with PKCE, chunked media upload (initialize / append /
  finalize / status), `POST /2/tweets`; posting needs a cost acknowledgement
  (pay-per-use, $0.015 per post) and is never repeated automatically when an
  answer was lost.
- Share & Export: per-platform text and settings, connected accounts, one
  review dialog and confirmation before anything is sent, live per-platform
  status with post IDs and links, safe retry and cancel. Settings →
  Publishing accounts configures apps, media hosting and connections.
- Correction: X's 2 min 20 s / 512 MB video limit applies to Direct Messages;
  posts allow 20 min and 8 GB without Premium. The export package checks now
  use the post limits.
- Tests never reach the network: the publishing transport is blocked in
  conftest and every platform is tested against a fake API.

### Share & Export, and a simpler Studio
- **Share & Export** (`share.py`, docs/SHARING.md): choose a rendered clip and
  any of YouTube, Instagram, TikTok and X. YouTube reuses the existing upload
  queue (preparing creates the draft; the upload still starts only from
  "Upload to YouTube…" with confirmation). Instagram, TikTok and X get a
  ready-to-upload package per platform in `<project>/share/<clip>/<platform>/`
  (caption, hashtags, cover, metadata, instructions); the rendered MP4 is reused,
  never re-rendered or copied. Destinations are prepared independently: one
  failure keeps the others. Statuses: Not prepared, Preparing, Ready to upload,
  Uploading, Published (only a YouTube upload with its URL), Failed, Needs
  attention. Packages are never shown as published. Platform text rules come
  from the platforms' documentation and are warnings; text is never shortened
  for you. X is counted as X does (NFC, weighted ranges incl. Indian scripts,
  one emoji = 2 however composed, links 23; standard-account limits, Premium
  not assumed); TikTok in UTF-16 units; Instagram conservatively in UTF-16
  units. The page and `share.py` use the same counting. Upload & export history lists queue uploads and packages; campaign
  publishing is unchanged. The share record (`share/share.json`) is kept by
  storage cleanup; packages are regenerable supporting files.
- Navigation: Home, Projects, Campaigns, Share & Export and Settings in the
  left rail (with the project list below). Home starts a project (format
  first; speed, compute, model and caption style under Advanced options),
  continues recent projects and keeps live recording, YouTube discovery and
  channel monitoring under "More ways to start". Projects is the former
  dashboard (pipeline, jobs, upload queue, activity). Settings gathers the
  YouTube account and upload limits, AI, automation, brand presets and
  storage. `#dashboard`, `#campaigns/<id>` and the other links still work.
- Clip Studio: a "Next step" bar shows the project's progress (Import →
  Share) and one recommended action; clip settings show the basics (how clips
  are found, format, length, framing, caption style, brand) with everything
  else under Advanced settings; Caption look starts collapsed. Each rendered
  clip has Share & export…. Every setting and control is still there.
- Fixes: on phones and tablets the page no longer scrolls sideways (screen
  reader labels inside tables escaped their scroll box); background polling no
  longer re-renders the rendered-clips list when nothing changed, so a click
  on a clip's button is no longer lost and its checkbox stays ticked.

### Long-form gaming clips: 75-120 s stories, streamer on top, tracked gameplay
- Story discovery (prompt v7): the judge follows whole situations (setup,
  event, reaction, payoff) and gives each story's natural range, the wider
  range that still belongs to the same story, and its beats. Chopify, not the
  AI, enforces the length: a short story grows only inside its related range
  (never padded with unrelated footage) and is rejected with the reason
  otherwise; a long one never loses its setup or payoff. Starts on "and/but..."
  move back, ends on a dangling word move forward. Parts are 6 minutes with a
  2-minute overlap, so every story up to 120 s lies inside one part. (Prompt v6,
  which stated the length as a hard rule, made the 20B judge refuse every part
  of the real GTA video: "no event that lasts 75-120 seconds".)
- New story projects default to 75-120 s; story clips under the project minimum
  are never exported; a campaign maximum below the minimum is reported as a
  clip length conflict.
- Story clip boundaries are whole words and whole sentences, with exact
  limits (no tolerance): before render each story clip's start moves to the
  beginning of its sentence and a cut ending moves forward to where the
  sentence finishes (however far, within the maximum) or back to the previous
  complete sentence; a short clip is extended into the following pause or by
  whole sentences. A clip with no valid boundary inside the limits, or whose
  encoded file measures outside them (ffprobe), is not exported and is marked
  for review. Tightening is skipped when it would take a story under its minimum.
- A long provider rate limit ("wait about 2034s") stops AI calls for the rest of
  the run; judged parts are cached and the next Find clips judges only the rest.
- Visual check (`visual_check.py`): every selected story is sampled at 1 frame/s
  and checked with local CPU detectors (NanoDet-Plus, Apache-2.0, 3.8 MB, via
  OpenCV; YuNet faces). What the transcript describes (vehicle, aircraft, boat,
  bike, people) is compared with what is detected outside the facecam; a story
  whose described subject is never seen moves to review. Helicopters cannot be
  verified (no such class). Evidence stays separated: transcript, audio,
  visual, unverified.
- Layout "stream" (`gamelayout.py`, `render_clips._stream_graph`): facecam on
  top (35 % by default), gameplay below, 1080x1920. The webcam region is found
  from the small face that stays in a corner plus the detected person box around
  it (cut-out webcams), snapped to a visible border, or marked by hand in Studio
  (saved per project). The webcam is covered in the gameplay panel with a
  feathered, mirrored blur of the gameplay next to it, so the streamer never
  appears twice; editor cuts to a full-screen camera put the face on top and a
  dim blur below. The gameplay crop follows the tracked subject (people and
  vehicles; person-to-vehicle hand-over; prediction, reacquisition) with safe
  margins, lead, easing and a speed limit, and shows the whole frame whenever
  the subject is unknown or too big. Captions sit just below the facecam.
- Renders are fully decoded after encoding (not only probed), and an existing
  clip is never overwritten (`name-2.mp4`).
- Studio: layout option, split ratio, gameplay framing (follow / wide / fixed),
  facecam detection, a drag-to-mark facecam tool, a composed layout preview,
  and per-clip visual/story-length lines.

### Fix: story mode found almost no clips, and the candidate list crashed
- Studio: story-mode candidates have boundary notes without `original`, so
  the candidate list threw an error and left a stale "No scored candidates
  yet / No clips at 0.0+" summary while the API held real candidates.
- Discovery (prompt version 4): the judge was told "return none rather than
  weak ones" and, for campaigns, to prefer campaign fit, so on a 69-minute
  GTA video it proposed 1 story in 18 parts. It now lists up to 6 moments
  per part with honest scores and Chopify's single threshold decides;
  campaign fit is rated separately and is never a reason to drop a moment.
- Running context (prompt version 5): only parts that produced stories feed
  the "story so far", and summaries must describe events. Verdicts from
  empty parts ("repetitive commentary, no clear event") had been carried
  forward and made the judge reject every later part (same part: 0 moments
  with them, 5 without). Strong/good tiers use story quality, not the
  campaign-blended ranking.
- A selection with unjudged parts (rate limit, network) is no longer cached
  as final: the next Find clips judges only the missing parts. Stories
  overlapping by 30 % (was 50 %) are duplicates, since lead-in makes
  neighbours grow into each other.
- Gaming cues: lines clearly louder than usual are marked `!`/`!!` from the
  cached audio timeline, and long stretches without speech are shown. No
  visual analysis is used; the selection says which signals were used.
- Complete clips: short stories get up to 8 s of lead-in, stories whose
  loudest moment is at the very start get their build-up, loud action after
  the end is kept (up to 6 s); stories the judge rates incomplete are
  rejected. Each candidate has a breakdown (quality, completeness, hook,
  context, event, payoff, engagement; campaign fit separately).
- Diagnostics: selection.json records the discovery funnel (coverage, parts
  judged/empty/failed/cached, moments, scored, strong/good/review/rejected),
  every rejection with its reason and below-threshold stories for review;
  Studio shows them under "Discovery details" with "Add to candidates".
  Empty results, AI failures and partial analysis are reported as such.
- The topic field guides story mode instead of replacing it with strict
  keyword search (automatic mode keeps strict search). The campaign
  selection key includes the story prompt version.
- A campaign requirement filed as a duration but worded as a percentage or
  engagement target (e.g. "MINIMUM 0.75% Engagement") is never used as
  seconds, is flagged for review on analysis and is not measured as length.

### Fix: campaign brief analysis failed on real briefs (Groq HTTP 400)
- Cause: the requirement schema was strict-mode compatible, so Groq checked
  the whole answer and refused it ("Generated JSON does not match the expected
  schema ... /requirements/28 ... missing properties") when one item of a long
  list (a dense guide gave ~29 items, at the output limit) lacked fields;
  Chopify then stopped without a retry.
- The schema now requires only category, instruction and quote, so Groq answers
  in JSON mode and Chopify validates every item: missing or invalid fields are
  named on the item, which becomes "requires clarification" (never confirmed);
  quotations are never invented; confidence must be 0-1 (missing = 0);
  invalid platforms are reported; bare text items are kept.
- Parts hold at most 12 instruction lines; at most 20 items per answer.
  Incomplete items get one targeted repair request per part. A part whose
  output stays unusable (including Groq's schema 400) is retried, halved
  (twice), and finally its lines are listed for review. Access errors (quota,
  key, other 400s) stop with a readable message and change nothing.
- Every draft is checked against the schema before it is saved. DOCX line
  breaks, tabs and tables are read. AI "conflicts" that say there is no
  conflict no longer block approval.

### Campaign production (Phases 12-15)
- Phase 12 - campaign-aware discovery: projects link to a campaign; Story
  mode ranks moments by campaign fit and requirement coverage, with
  validated requirement ids and real transcript evidence; campaign length
  rules; separate cache.
- Phase 13 - editing and branding: render settings derived from the
  requirements (aspect, resolution, logo position/size/timing, on-screen
  text), campaign logo with aspect ratio and transparency kept, banner and
  intro/outro text, campaign resolution; settings in the render cache key;
  no partial files after failures or cancellation.
- Phase 14 - compliance checker on the rendered file: ffprobe, full decode,
  logo frame comparison, OCR, post metadata, transcript-only AI checks and
  manual items; Pass / Needs Fix / Manual Check / Not Specified / Unable to
  Verify with evidence and fixes; stale detection.
- Phase 15 - publishing and tracking: campaign metadata, YouTube through the
  existing upload queue, export packages for TikTok/Instagram/X, URL
  recording, submission and user-entered review, publishing history.
- Studio: Campaigns -> Production tab. Docs: docs/CAMPAIGNS.md.

### Campaign requirement interpreter (Phase 11)
- `campaign_requirements.py`: **Analyze Campaign Brief** reads the original
  brief and the text of reference documents (TXT/MD/CSV/JSON, DOCX, PPTX,
  XLSX, PDF; images, video and audio are listed as not read) through the AI
  Gateway's configured text route (Groq GPT-OSS-20B by default). Long texts
  are analysed in ~5,000-character parts with the earlier findings as
  context, sized for the Groq free plan's 8,000 tokens/minute.
- Versioned schema (`chopify.campaign_requirements` v1) with 36 categories
  in five sections (identity, clip discovery, video editing, publication,
  restrictions). Every requirement has an id, category, instruction,
  normalized value, type (hard/soft/info), verification
  (automatic/AI-assisted/manual), confidence, the exact quotation (verified
  against the source; unverifiable quotations are flagged), status and
  platform scope. Unstated categories are shown as "Unspecified", never
  guessed. Brief lines no requirement covers become "unclassified" items for
  review. Contradictions (reported by the AI or different values for
  single-valued settings, including minimum > maximum duration) are
  conflicts that block approval.
- Review screen in Studio (Campaigns -> Requirements): counts, sections,
  expandable quotations, edit, add, remove, conflict resolution, save
  (revision-protected) and approval. States: not analyzed, draft awaiting
  review, approved. Re-analysis never replaces approved requirements; it
  asks before replacing an edited draft or an approval, and every analysis,
  approval and replaced draft is kept as a version. Only approved
  requirements are exposed to later phases (`approved_requirements`).
- AI answers are cached per text part; an unchanged campaign makes no
  requests. Rate limits are waited out, malformed answers are retried once,
  quota exhaustion stops the analysis without changing anything and without
  switching providers.

### Campaign workspace (Phase 10)
- `campaigns.py`: campaign profiles (name, URL, platforms YouTube/TikTok/
  Instagram/X, the original brief stored exactly as pasted, permitted source
  URLs and channels, required mentions and hashtags, caption template,
  notes), each with a stable id (`cmp_...`) and its own folder in Chopify's
  configuration folder (`%APPDATA%\Chopify\campaigns` or
  `$CHOPIFY_CONFIG/campaigns`), never in the repository. Saves are atomic and
  carry a revision; a stale save is refused (HTTP 409) instead of
  overwriting newer changes. A `structured` field is reserved for later
  phases.
- Logo (PNG/JPG/WebP/GIF/BMP, up to 10 MB; transparency detected for PNG)
  and reference files (images, videos, PDF, documents, audio, ZIP) are
  stored as copies after extension and content-signature checks with
  per-kind size limits. Removing a file, duplicating a campaign (with its
  own copies of every file) and removing a campaign (confirmed by typing its
  name; links are removed as links only) never touch files outside
  Chopify's campaign storage.
- Studio: a **Campaigns** screen with a profile list, editor, logo preview on
  a transparency checkerboard, file list with previews, sizes and removal.
  No change to clipping, rendering, publishing, downloading or live
  clipping.

### Story-based clip mode; Auto-publish category fix; caption fix
- `story.py`: clip mode "story" (default for new projects; "auto" scoring
  kept and still used by existing projects). The AI judge reads the whole
  transcript in ~5-minute parts with a running "story so far", proposes
  complete stories (hook, context, middle, payoff, coherence, engagement
  0-10); Chopify validates them against sentence timestamps, keeps clips
  15-120 s without cutting the payoff, penalises dead air, removes
  overlapping/duplicate stories and selects adaptively (floor 5.0, within
  2.5 of the best, length-based cap). Judgements are cached per part.
  Studio: "How clips are found" in project settings.
- Gateway/Groq: optional `reasoning` and `max_output_tokens` hints; story
  mode asks gpt-oss for low reasoning (default reasoning left long JSON
  answers empty - HTTP 400 "Failed to validate JSON").
- Fix: Auto-publish consent failed with HTTP 400 incompatibleParameters
  (videoCategories.list was sent `id` and `regionCode`; it accepts one).
  The region's categories are listed and category 20 is checked there.
- Fix: styled YouTube caption tracks doubled every word (each event comes
  once per pen); duplicates are skipped. `SUBTITLE_VERSION` 2 rebuilds
  caption transcripts on the next Find clips.

### YouTube downloading enabled (owner's decision, 2026-11-25)
- The Phase 0 YouTube download switch is removed (`CHOPIFY_YOUTUBE_DOWNLOADS`,
  `features.json` `youtube_downloads`, `compliance.require/blocked`). Find
  clips downloads YouTube watch, youtu.be, Shorts and live links with yt-dlp
  into the project folder and runs the normal pipeline through the
  scheduler; Check source reads links with yt-dlp (official API as
  fallback); the Record button works again.
- YouTube live streams can be live sessions (`live_ingest`: yt-dlp resolves
  the HLS address at every connect; links that are not live are refused).
- `ytdlp.py`: every yt-dlp call adds `--js-runtimes node` when Node.js is
  installed; `yt-dlp-ejs` (challenge solver) added; yt-dlp 2026.11.23.
- Network failures while downloading retry up to three times.
- Monitoring other channels stays opt-in (`CHOPIFY_YOUTUBE_MONITORING` /
  `features.json` `youtube_monitoring`); own-channel uploads now become projects.
- Fix: projects created by Studio's Find clips now follow the AI settings'
  routes (Groq) - form validation used to fill in local defaults first.
- docs/COMPLIANCE.md records the policy trade-off (YouTube API Developer
  Policies III.E.1) accepted by the owner.
- Fix: Find clips requests without an aspect ratio now get the new-project
  defaults (9:16 Shorts) instead of the CLI's 16:9.
- Real tests (openly licensed / public-domain material): NASA ScienceCasts
  watch link -> download, Groq transcription and judging, two 1080x1920
  Shorts; youtu.be and /shorts/ links -> download and transcription; NASA ISS
  live stream -> live session (175 s buffered at 720p). Groq Free, $0.

### Phase 9: integration, resilience and performance testing
- `winjob.py`: Studio's workers and live ffmpeg processes join a Windows Job
  Object (kill-on-close); killing Studio no longer leaves workers running.
- `ai/slots.py`: machine-wide limit of 2 concurrent requests per AI provider
  across Studio and all workers (OS file locks, released if a process dies);
  `max_concurrent_requests` setting (1-4).
- Renders encode to `_partial-<name>` and are renamed only after
  verification, so an interrupted render never looks like a finished clip;
  Studio lists ignore `_` files.
- Live judging transcribes peak-45 s..peak+20 s (smaller uploads); partial
  live segments left by a stop/crash are deleted.
- `ai/providers/simulated.py` (only with `CHOPIFY_AI_SIMULATE=1`) for load
  tests; harnesses `tools/stress.py`, `tools/recovery_test.py`,
  `tools/groq_check.py`, `tools/startup_check.py`, `tools/harness.py`.
- docs/WORKFLOWS.md: user guide for startup, project menu, five sources,
  OBS/SRT live sessions, live clipping, auto-publish and discovery.

### Phase 8: YouTube gaming discovery (official Data API)
- `discovery.py`: game/keyword search (`search.list`, Gaming category,
  optional live-only, user-chosen order), YouTube's most-popular Gaming
  chart per region, link-only watchlist ("Add" never downloads or creates a
  project; duplicates refused). Results shown as returned with "Results from
  YouTube" attribution, channel links and the YouTube Terms link; search
  cache 1 h; watchlist refreshed via `videos.list` after 25 days and deleted
  by 29 days; deleted videos removed; own search.list daily ledger (100);
  everything deleted on YouTube disconnect.
- Studio: Dashboard "Discover gaming videos" panel; CSP allows thumbnails
  from i.ytimg.com only.
- Fixes: concurrent discovery writes (shared lock, retrying replace);
  "View storage" now reads its own `/api/projects/<id>/storage` endpoint
  (the plan endpoint omitted totals).

### Phase 7: consent-based YouTube publishing
- `publish_consent.py`: per-project (or live session) consent with an
  explicitly chosen destination channel, visibility (no default; public
  needs typing PUBLIC), made-for-kids declaration (never assumed), Gaming
  category 20 checked as assignable for the user's region via
  `videoCategories.list`, approved title/description templates, daily limit
  and minimum score. `AutoPublisher` queues finished clips (live clips and
  exported VOD clips) through the existing approval-gated upload queue;
  refuses when the connected channel differs; revocation withdraws queued
  uploads and keeps history. Finished uploads are verified with
  `videos.list` after each upload run.
- Studio: "Auto-publish…" consent dialog in the project view, turn-off
  dialog, `/api/projects/<id>/consent|consent-preview|consent-revoke`.

### Phase 6: continuous live clipping
- `live_clipper.py`: per-session detection of loud moments (robust
  median/MAD baseline, cooldown, hourly cap), ring pins for setup/payoff,
  queued AI evaluation (gateway transcription + `highlights` judge) as
  scheduler `ai` tasks that retry with backoff on quota/rate limits while
  ingestion continues, boundary refinement (`boundaries.refine_segments`,
  120 s hard maximum) and rendering with the unchanged `render_clips.render`
  into the session's `clips` folder. Candidates persist in
  `live/candidates.json`. Flag `live_clipping` (on).
- Studio: live candidates and their state in the Live panel.

### Phase 5: live ingestion and ring buffers
- `live_ingest.py`: sessions from an OBS output folder (follows the growing
  MKV/FLV/TS, switches to new recordings), SRT (listener or caller) or an
  authorized direct HLS/RTMP/HTTP feed (YouTube refused, no yt-dlp); ~6 s
  MPEG-TS segments (stream copy); SQLite segment index; ring buffer (30 min
  default) with pins for potential clips; disk watchdog (shrink below
  10 GB free, stop below 5 GB, pins kept); reconnect with backoff; graceful
  ffmpeg stop; sessions resume after a Studio restart; 5 sessions max,
  sharing the scheduler's source slots (a sixth is refused, never queued).
- Studio: Dashboard "Live sessions" panel and `/api/live`, `/api/live/start`,
  `/api/live/<id>/stop`.

### Phase 4: gameplay-only scene classification (observation)
- `scenes.py`: keyframe motion, static/loop detection, HUD stability, audio
  RMS, RapidOCR keywords on a few frames, optional gateway vision (max 10
  frames, privacy rules apply). Labels gameplay / starting_soon / intro /
  menu / loading / brb / outro / static / unknown; `scenes.json` per project
  and a scene tag on each candidate. Nothing is cut (`scene_filtering` off).
- `scene_eval.py`: labelling page, time-weighted scoring against the targets,
  synthetic stream generator.
- Dependency: `rapidocr-onnxruntime` (optional; onnxruntime was present).

### Phase 3: project administration and dialogs
- Human-readable project titles (`project_admin.display_title`), rename,
  three-dot project menu (rename, open folder, view storage, delete).
- Safe project deletion: "delete project, keep final clips" (default) or
  "delete clips too" with the clip count typed; refuses junction/symlink
  project folders, removes links inside a project as links only, never
  unlinks a file resolving outside the project, refuses busy projects and
  pending uploads, keeps upload history.
- Studio dialog (`askDialog`) replaces every native alert/confirm/prompt.
- Sidebar shows scheduler source slots.

### Phase 2: five-source persistent scheduler
- `scheduler.py`: SQLite queue with 5 source slots, waiting queue (live
  first), separate ingest/analysis/AI/render pools (render 1, max 2), GPU
  resource slot, leases with crash recovery and leftover-worker stop, retries
  with backoff, independent cancellation that keeps finished clips, disk and
  memory floors. `features.py` flags; Studio uses it by default.
- Studio: Find clips / Export run through the scheduler; `/api/scheduler`
  settings; status includes source slots.

### Phase 1 validation (live, Groq Free)
- Groq health, `whisper-large-v3-turbo` / `whisper-large-v3` transcription and
  `gpt-oss-20b` strict JSON verified live on synthetic speech at $0; ledger
  accounting verified. New projects default to the Groq routes. See docs/AI.md.

### Configuration: `.env` for provider keys
- New `envconfig.py`: the single `.env` loader (python-dotenv parser). Reads
  `.env` from the Chopify folder regardless of the working directory; OS
  environment variables win; values stay out of `os.environ`; malformed or
  missing files never stop Chopify and are reported by line number only.
- Provider keys (`GROQ_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY`,
  `NVIDIA_API_KEY`) and `CHOPIFY_YOUTUBE_API_KEY` come only from `.env` / the
  environment. Studio's Save/Remove key actions are gone (the API answers 410);
  the AI panel shows the `.env` path, configured status and last 4 characters.
  The old `ai_keys.bin` is no longer read and is reported, never deleted.
- `.env` spending settings are defaults and ceilings (`CHOPIFY_AI_*`); Groq
  plan from `CHOPIFY_GROQ_PLAN`, default free.
- Groq free plan: live `x-ratelimit-*` headers respected (pause before the
  limit), 429 without Retry-After waits for the reset, "limited" requests
  counted and shown separately; every audio piece size-checked before upload.
- NVIDIA trial: cannot be a project route; each model must be approved first.
- Logs also redact the exact values of secret variables. `.gitignore` covers
  `.env`, `.env.*` (not `.env.example`) and `ai_keys.bin`.

### AI Gateway (Phase 1)
- `ai/` package: one gateway for transcription, text/JSON and vision with
  interchangeable providers (local faster-whisper + Ollama, Groq, OpenRouter,
  Gemini, NVIDIA trial), normalized results, retries (backoff, Retry-After),
  quota cooldowns, request IDs and a usage ledger (SQLite, no content).
- Policy: free-only by default, paid calls off, $0 budgets, unknown prices
  treated as paid, no automatic paid fallback, optional local fallback. Real
  recordings only to providers whose terms allow it: Groq after confirming
  Zero Data Retention, OpenRouter with zdr + data_collection: deny and no
  fallbacks, Gemini free and NVIDIA trial synthetic-only.
- Keys stored with DPAPI or environment variables, shown only as the last 4
  characters; provider key formats redacted from logs.
- Studio dashboard: AI panel (providers, keys, privacy, health, routes,
  budgets) and AI usage table.
- Existing judging, metadata, Hinglish polishing and transcription use the
  gateway through `llm_provider: gateway` and `transcriber: provider:model`;
  saved projects keep their local settings.
- `python -m ai.benchmark` (transcription, judging, synthetic). See docs/AI.md.

### Compliance (Phase 0.1)
- Feature-level YouTube capabilities instead of one blanket block. Check
  source works again through the official Data API (`videos.list`: title,
  channel, duration, live state, views; clear "not found" and quota
  messages; never a yt-dlp fallback). Own-channel monitoring uses
  `channels.list` + `playlistItems.list` + `videos.list` and reports new
  uploads with a link (metadata only). Other channels are kept but marked
  inactive (Developer Policies III.E.2). Audiovisual downloads, URL live
  recording and unofficial captions stay off; `captions.download` deferred.
  API keys (`CHOPIFY_YOUTUBE_API_KEY`, optional) are redacted from logs.

### Compliance (Phase 0)
- YouTube downloads are turned off by default (YouTube API Developer
  Policies III.E.1: no copies of YouTube audiovisual content without written
  approval). Blocked for new work: URL audio/video, section and full
  downloads, yt-dlp metadata probes, caption fetching, live recording and
  channel monitoring. Studio, the CLI and batch mode explain why and create
  nothing. Local files, other sites, existing projects and the official Data
  API are unchanged. Reversible: `features.json` `{"youtube_downloads": true}`
  or `CHOPIFY_YOUTUBE_DOWNLOADS=1` (docs/COMPLIANCE.md).

### Shorts output and Studio corrections
- New projects default to Shorts: 9:16 (1080x1920), clips 15-120 s. For 9:16
  the 120 s limit is hard: settings above it are saved as 120, duration
  refinement rejects a clip that cannot be self-contained within the limit
  instead of cutting it, selection drops anything longer, and preview/export
  refuse an over-long edited clip. Landscape 16:9 stays available with its own
  maximum. The selection summary shows the real length range and the limit.
- Exports have square pixels (setsar=1); facecam-on-top 9:16 clips were
  1080x1920 with SAR 1955:1962 and displayed as 1080x1927. Render cache key
  versioned so a re-export writes a new, correct file.
- One shared player: Watch previews and rendered clips load into the main
  player with a PREVIEW / FINAL EXPORT label; clip cards no longer embed
  their own players (Play, download, publish and delete stay on the card).
- Titles come from each clip's own final range: YouTube caption artifacts
  ("[ __ ]", ">>"), stutters, repeated phrases and dangling endings removed.
- Status shows what is really running ("Export: Whisper word timing for 6
  clips", "Export: rendering clip 2 of 6"); a saved running status with no
  live job is shown as stale. Project page counts selected, queued,
  rendering, exported and failed clips separately.
- Section downloads get time in proportion to their length (they ran at
  ~1.3 s per second and every section over ~2 minutes "stalled"); the
  whole-video fallback no longer starts without room to download and merge it.

### Storage
- Storage management (docs/STORAGE.md): final clips are kept forever and
  never deleted automatically. Supporting files (downloads, previews,
  transcripts, caption/AI caches, intermediate files) are cleaned up only
  after every final clip of a project is uploaded, YouTube reports each
  video processed (videos.list), the clips pass media checks and nothing is
  running. Journaled, resumable and idempotent; failed, processing or
  unverifiable uploads keep everything. Automatic for new projects only.
- Manual deletion of final clips with a confirmation listing every file,
  its size and upload state.
- Dashboard Storage panel: usage by category and project, reclaimable space,
  clean up one or all eligible projects, delete clips.

### Performance
- Subtitle-first transcription: a URL's own YouTube captions (manual first,
  then YouTube's speech track, spoken language only, never translations)
  drive clip discovery after quality checks and a Whisper spot check of
  three 30-second windows (text, language and timeline). Only exported clips
  are transcribed with Whisper. A 62-minute video: speech-to-text 68 min ->
  40 s, Find clips 70 min -> 3 min. Refused captions fall back to Whisper
  with the reason shown. See docs/PERFORMANCE.md.
- Speed profiles Accurate / Balanced (default) / Fast. All keep Whisper
  medium, beam 5: small, beam 1 and batched decoding lost Hindi speech.
- New projects use Compute: Auto (GPU when it works); a CPU fallback is shown
  as a warning, and an explicit GPU request that cannot work fails clearly.
  Studio shows the planned mode before starting and the real device after.
- Whisper chunks are reused only with matching model/decoding/precision;
  a checkpoint is saved every 2 audio minutes inside a chunk; progress shows
  minutes transcribed and time left. The Whisper model is released before
  the AI judge needs the GPU.

### Fixed
- Studio's Find clips form never sent a device, so every new project was
  transcribed on the CPU.
- The project page could stay on "queued" when a job finished very quickly.

### Added
- Phase 6 automation dashboard (`#dashboard`): per-project stage pipeline with
  progress, job and upload queues, pause/resume of processing and uploads,
  retry and cancel, failure diagnosis with recovery advice, activity log.
- Duplicate-source prevention for batch and monitoring (YouTube video ID or
  resolved file path).
- Optional YouTube channel monitoring: new videos become projects, live
  streams are recorded; daily limit; never publishes.
- Restart recovery: interrupted processing jobs are queued again (setting).
- Output-language policy: captions, SRT, hooks, file names and YouTube
  metadata are Roman-script Hinglish/English, never Devanagari
  (`hinglish.py`, `transcript.display.json`).
- GPU transcription finds pip-installed CUDA DLLs in the virtual environment.
- AI judgments are saved one by one (atomic, locked), so a stopped run
  continues where it stopped.

### Fixed
- Studio "Find clips" did nothing: the hidden live-recording "Max hours" field
  (min 0.1, step 0.5, default 12) was invalid, so the browser blocked the form
  without a message or request. The step is now 0.1 and the form no longer
  depends on hidden recording options.
- Check source and downloads now show yt-dlp's real reason (e.g. "This video
  is unavailable") instead of a generic message.

### Added (diagnostics)
- Structured JSON-lines logs in `logs/` (request, project, job, stage ids,
  tracebacks; rotated; secrets redacted) and `python applog.py` to read them.
- Request IDs on every Studio response; unexpected errors answer HTTP 500
  with the request ID instead of a dropped connection.
- Find clips: duplicate-click guard, "Submitting..." state, time limits,
  connection-lost banner, project status panel (now / last done / progress,
  error and what to do). Projects whose job cannot be queued are marked
  failed, never left waiting.

### Changed
- Hindi/Hinglish YouTube metadata: English, Devanagari, repetitive or copied
  AI titles/descriptions are retried with a Hinglish instruction and otherwise
  replaced by the speaker's own lines (noted in the draft); English speech
  stays English. Outdated unpublished AI drafts are re-drafted when opened.
- More natural Hinglish transliteration (mast, saaf, liye, gaye, rehna);
  caption render caches are refreshed (policy version 2).
- `job.log` is appended per run (rotated at 2 MB) instead of overwritten.
- Studio ignores browser disconnects (WinError 10053) instead of printing
  tracebacks.

- `python chopify.py --version` prints the release version and exits 0 without
  requiring a source, ffmpeg or network.
- `python chopify.py --list-styles` prints the 13 caption preset names and
  exits 0 before any source check or preflight.
- `docs/CLI.md` documents every CLI flag, grouped by input, scoring/discovery,
  captions, output, batch/project and diagnostics; linked from the README and
  embedded in `llms-full.txt`.

## [1.4.0] - 2026-11-05

### Added
- Local browser dashboard with project review, progress, logs, previews, caption
  editing, candidate selection and downloadable exports.
- Caption Studio with 13 presets, full typography/layout controls, word motion,
  highlighting, boxed backgrounds, and a source-synced overlay with 5-second
  preview.
- Automatic per-cue emphasis for numbers, money, ALL-CAPS and power words, plus
  optional deterministic emoji, capped at two emphasis words and one emoji per cue.
- Reusable caption presets through brand JSON; project caption overrides persist
  in `project.json` and layer over preset and brand values.
- Shared caption CLI flags and `--caption-json` for `chopify.py` and
  `render_clips.py`.
- Optional `hidden` and `emphasis` flags on transcript words; both burnt captions
  and SRT honor them.
- Direct local video input (MP4, MOV, MKV, WebM, M4V, AVI).
- Resumable projects with stage invalidation, per-clip checkpoints, and distinct
  output names for render variants; partial failures retain successful clips.
- Automatic long-source path: sources of 2 hours or more, 8 GB estimated download,
  or unknown duration use an audio-first probe and resumable ingest. Short
  sources keep the original single-pass workflow.
- Long URLs download audio only, or lowest-resolution video when there is no
  audio; an audio track with no speech also switches to the low-resolution video
  so silent gameplay and streams can score from visual evidence. Local long files
  are read in place.
- Long-source Studio review: project detail exposes source metadata, progress,
  per-clip render errors, and whether the full source is playable. Watch on a
  long URL candidate queues a 480p preview from its downloaded section and plays
  the result.
- Resumable 30-minute transcription chunks with 30-second overlap merging and
  global word times (`transcript.partNNN.json`).
- Resumable 30-minute discovery blocks with `max_len` boundary context
  (`candidates.partNNN.json`).
- Selected-range section rendering for long URLs: 10-second padding, 30-second
  merge gap, 10-minute cap, `source_offset` global-to-local time mapping, and
  automatic cleanup after a successful final render.
- Per-clip section and render errors (`render_errors`) keep successful outputs
  and cached sections for retry.
- Exhaustive sentence-seeded discovery with an AI-chosen duration ladder,
  `candidates.json` / `selection.json` diagnostics, and paginated Studio review.
- Fully local audio-evidence timeline with cached 1 Hz features, content
  profiles, adaptive evidence weights, and a 7.0 text floor for speech-sparse
  windows.
- Action-only and speech-sparse clip discovery using audio event seeds, grid
  seeds for varying tracks without peaks, and a clear failure for flat sources.
- Fully local visual evidence from cached 2 fps analysis: motion spikes,
  scene/UI changes, facecam presence, action arcs, and boundary quiet, plus a
  sparse whole-source baseline.
- Silent and no-commentary gameplay, PC-game, and stream support: flat audio is
  treated as unavailable so visual action can score on its own.
- Visual shortlisting before frame decoding, visual-only seeds for silent
  footage, a 6.0 cap for flat action windows, and evidence-checked boundary
  refinement.
- Visual diagnostics in `candidates.json` and `selection.json`:
  `visual_baseline`, `visual_ranges`, `visual_sections`, and warnings.
- `evidence` fields in `candidates.json` and `segments.json`, plus
  `evidence_available` and profile metadata in `selection.json`.
- Guided CLI prompts for minimum score and preferred length, plus `--no-input`
  and `--explain` for scripts and review.
- Serial batch queue with isolated folders and aggregate failure reporting.
- Word/timestamp editing and clip-relative SRT, including retimed tightened cuts.
- Validated reusable JSON brand presets for fonts, colors, size, margins and logo.
  Brand files now accept every Caption Studio field.
- Semantic clip search with optional local Ollama embeddings and document caching.
- Vertical podcast split-screen with two adjustable fixed crop centers.
- Workflow, troubleshooting, local API, and machine-readable product documentation.
- Static documentation website with canonical/social metadata, JSON-LD, sitemap
  and a GitHub Pages deployment workflow.
- One-command installers for Windows and macOS/Linux, a contributor guide,
  issue templates, and a 1280x640 social preview for the documentation site.

### Changed
- Default minimum clip score is now 8.0 (was 6.5 heuristic / 8.0 LLM).
- Long sources select the audio-first, chunked, block-scanned, section-rendered
  path automatically; there is no duration ceiling or mode toggle.
- Render cache keys include the section offset and section identity, so long
  project retries reuse finished clips without re-downloading their sections.
- Every clip at or above the threshold is returned by default; the ten-clip cap
  is now opt-in through `--max-clips`.
- Clip length is selected from a duration ladder; `--preferred-len` is a soft
  preference rather than a fixed target.
- Default clip range is 15-300 seconds (was 20-75).
- Audio evidence adjusts the calibrated text score through the source profile
  and evidence weight; content profiles never change the user-facing threshold.
- Combined audio and visual evidence uses 60/40 weighting; one modality is
  shrunk toward neutral, and text remains the final fallback.
- Discovery cache keys include the visual feature version, so an analysis
  upgrade invalidates only affected work.
- Discovery and selection are cached separately, so changing the score
  re-filters without rescanning the transcript.
- Matching successful stages resume by default; `--no-resume` forces processing.
- Caption style resolution is named preset, then brand preset, then per-project
  override; aspect defaults fill unset font size and margin.
- SRT cue grouping follows the caption style's words-per-cue value on project
  renders.
- Docs clarify setup downloads, fixed framing, language limits and score meaning.

### Fixed
- Overlapping candidate windows are no longer blocked by marking covered
  sentences as taken.
- Zero passing clips now writes an empty segment list instead of a fallback clip.
- LLM reranking now adjusts the evidence-aware final score instead of the raw
  text score, and no longer compounds an earlier adjustment on rerun.
- Split-screen draft panels use even YUV420 dimensions to avoid crashes in older
  ffmpeg/libass builds; padding preserves the intended preview resolution.
- Changed URL downloads cannot reuse an older source file.
- LLM prompt definitions are initialized before standalone scorer execution.
- Render failures return nonzero instead of reporting success.
- Relative output paths resolve before ffmpeg changes its working directory.
- Identical clip titles cannot overwrite each other's project exports.
- A failed long-source section records a per-clip error instead of discarding
  successful renders; remaining sections still render and retry later.
- Long-source preview playback no longer draws the source caption overlay over
  the already-rendered draft.
- A stalled long-source section download falls back to a full-source download
  and continues rendering with `source_offset=0`.

## [1.3.0] - 2026-09-06

### Added
- **Complete-thought clips**: every clip is grown or trimmed to end on a sentence
  with terminal punctuation, so clips never start or end mid-thought.
- **Keyword search** (`--search "pricing"`): bypass virality scoring and build
  clips around transcript sentences containing all your keywords.
- **Review workflow** (`--clips 1,3,5`): scoring prints a numbered candidate
  table; render only the rows you pick.
- **Preview drafts** (`--preview`): render fast 480p cuts (no poster or
  metadata) to check your picks before the full-quality render.
- **Dependency pre-flight check**: before any stage, verifies ffmpeg/ffprobe are
  on PATH, the ffmpeg build can encode H.264 (libx264) and AAC, and required
  Python packages are installed — each problem reported with a fix hint. Bypass
  with `--no-preflight`.

### Changed
- Candidate selection now shares a single window-growth routine
  (`_grow_window`) between virality scoring and keyword search, both enforcing
  the complete-thought rule.

[Unreleased]: https://github.com/mehbul/chopify/compare/v1.4.0...HEAD
[1.4.0]: https://github.com/mehbul/chopify/releases/tag/v1.4.0
[1.3.0]: https://github.com/mehbul/chopify/releases/tag/v1.3.0
