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
