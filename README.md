<p align="center">
  <img src="assets/banner.svg" alt="Chopify" width="720">
</p>

# Chopify

**Chopify turns long gaming and entertainment videos and live streams into
ready-to-post vertical Shorts.** It transcribes the footage, finds complete,
story-driven moments with AI, frames them for vertical video (with a stacked
streamer-over-gameplay layout for gaming streams), burns in animated captions,
and can publish them to YouTube and Instagram, or package them for TikTok and
X - with your explicit confirmation for every post.

Everything runs from **Chopify Studio**, a local web app on your own computer.
AI work goes through a provider-independent gateway: **Groq** (free plan) in
the cloud, or **local models** (faster-whisper and Ollama) when you prefer to
keep everything offline. **Chopify can run at zero cost**: every service it
uses has a free option, and paid calls are switched off by default.

---

## Contents

- [What it does](#what-it-does)
- [Key features](#key-features)
- [How it works](#how-it-works)
- [What you need](#what-you-need)
- [Installation, step by step (Windows)](#installation-step-by-step-windows)
- [Keys and accounts: what, where, how](#keys-and-accounts-what-where-how)
- [Configuration reference](#configuration-reference)
- [Using Chopify](#using-chopify)
- [Command line](#command-line)
- [Testing](#testing)
- [Troubleshooting](#troubleshooting)
- [Tech stack and project layout](#tech-stack-and-project-layout)
- [Documentation](#documentation)
- [Security and responsible use](#security-and-responsible-use)
- [Credits and license](#credits-and-license)

---

## What it does

| You give it | Chopify gives you |
|---|---|
| A local recording, a YouTube link (video, Shorts or live) or a direct media URL | Transcript, scored story candidates to review, and rendered 9:16 Shorts with captions |
| A gaming stream with a webcam | Shorts with the streamer on top (38%) and the whole gameplay below (62%) |
| Up to five live sources at once (OBS output folders, SRT feeds, direct streams, YouTube live) | A rolling buffer of each stream and clips cut automatically while the stream continues |
| A game or keyword | YouTube search results and the most-popular Gaming chart, with links and a watch list |
| Your confirmation and publishing choices | Clips published to YouTube and Instagram, and ready-to-post packages for TikTok and X |

## Key features

### Clip finding
- **Story-based clipping** (default for new projects): the AI judge reads the
  whole transcript in order, with a running "story so far", and proposes
  complete stories - a hook, enough context, a build-up and the payoff.
  Candidates are scored for hook, context, middle, payoff, coherence and
  engagement; overlaps and duplicates are removed.
- **Adaptive selection**: Chopify keeps the best stories relative to the video
  (never below a quality floor), up to a sensible number for its length.
- **Automatic score mode**: scored windows from speech, audio energy and visual
  evidence, judged by the AI and filtered by a minimum score.
- **Dynamic auto-duration**: clip boundaries snap to whole sentences, add the
  setup or payoff a moment needs, trim dead air and respect the Shorts limit
  (15-120 seconds).
- **Gameplay scene detection** (observation mode): labels gameplay, starting
  soon, menus, loading, BRB and outro screens and shows the label on each
  candidate. It does not discard footage yet.

### Gaming Shorts layout
- When a vertical clip comes from a stream with a webcam, Chopify finds the
  webcam over the whole video (corner or side) and renders a **fixed stacked
  layout**: 1080x1920, streamer in rows 0-729 (top 38%), gameplay in rows
  730-1919 (bottom 62%). No floating webcam, no picture-in-picture.
- **Whole gameplay**: the gameplay area outside the webcam is fitted inside the
  lower panel without cropping, so in-game subtitles, HUD and chat stay
  visible. The space around it is filled with a blurred, slightly darker copy
  of the same gameplay (never the webcam). Nothing is stretched.
- **Whole streamer**: the webcam's border is left out, and the crop is kept as
  wide as the webcam allows so the head and shoulders stay in frame.
- If the webcam cannot be found, the clip is not rendered and Studio tells you
  to mark the facecam region, instead of guessing a layout.

### Live streams
- **Live sessions** from an **OBS output folder**, **SRT** (listener or
  caller), **direct HLS/RTMP/HTTP feeds** or a **YouTube live stream**.
- Six-second segments in a **bounded ring buffer** (30 minutes by default),
  with **pins** that keep possible clips until they are rendered.
- **Continuous live clipping**: loud moments are detected against each stream's
  own baseline, judged by the AI once the payoff has been recorded, refined to
  whole sentences and rendered while ingestion keeps running.
- Reconnects with backoff, a disk watchdog, and automatic resume after a
  restart.

### Processing and reliability
- **Five-source scheduler**: up to five sources (live and recorded) run at
  once; separate worker pools for ingestion, analysis, AI and rendering.
- **Persistent queue** (SQLite) with leases: interrupted work resumes after a
  restart; worker processes end with Studio.
- **Safe cancellation**: clips already made are kept; interrupted renders never
  leave a broken file that looks finished.
- Disk and memory floors pause heavy work instead of failing.

### AI
- **AI Gateway** for transcription, text/JSON and vision with interchangeable
  providers: **Groq** (Whisper large-v3 turbo and GPT-OSS models), **local**
  faster-whisper and **Ollama** (Qwen2.5 3B by default), plus OpenRouter,
  Gemini and NVIDIA adapters with strict privacy rules.
- **Free-only by default**: paid calls are off, budgets are $0, unknown prices
  count as paid, and there is no automatic switch to a paid provider.
- Rate limits are respected; when a quota runs out, work pauses and is retried
  later instead of failing silently. A usage ledger shows requests, audio
  minutes, tokens and cost per model.

### Captions and output
- Vertical 1080x1920 Shorts (also 16:9 and 1:1), face-aware framing, loudness
  normalization (-14 LUFS), silence tightening, NVIDIA NVENC or x264 encoding.
- Animated burned-in captions with 14 caption styles, a Caption Studio for
  fonts, colours, position and word motion, brand presets and SRT export.
- Hindi and Hinglish speech is captioned in Roman script.

### Publishing and sharing
- **Share & Export**: choose a clip, choose destinations, adjust each
  platform's text, review every post, then publish. Each destination is a
  separate job; one failing never undoes another. A post is shown as
  **Published** only when the platform's API confirmed it.
- **YouTube**: your own channel through the YouTube Data API v3 (resumable
  upload, drafts, an approval step, a daily limit, quota tracking, duplicate
  prevention). New uploads are private unless you choose otherwise.
- **Instagram**: Reels through **Rizamo** (free plan, 2 accounts) by default, or
  Meta's own API as an alternative. Chopify never publishes the same clip to
  the same account twice and never re-sends an uncertain publication.
- **TikTok and X**: manual export packages (video, caption, cover and
  step-by-step instructions) that you post yourself.
- **Consent-based auto-publish** to YouTube per project or live session, with
  every setting chosen by you; consent can be withdrawn at any time.
- Only official APIs: no stored passwords, no browser automation, no scraping,
  no watermark.

### Campaigns
- **Campaign workspace** with the original brief, platforms, permitted sources,
  logo and reference files.
- **AI requirement interpreter**: the brief becomes structured, quoted
  requirements with conflict detection, review and approval.
- **Campaign-aware discovery**, **branding** (logo, on-screen text, format),
  a **compliance checker** for each rendered clip, and **publishing and
  submission tracking**. See [docs/CAMPAIGNS.md](docs/CAMPAIGNS.md).

### Projects, storage and Studio
- Readable project names with **rename**, a **⋯** menu (rename, open folder,
  storage, delete), **safe deletion** that can keep final clips, and storage
  cleanup after verified uploads. Final clips are never deleted automatically.
- A local, non-blocking web UI with background jobs, live progress and
  notifications.

## How it works

```
source (file, YouTube link, OBS/SRT/live feed)
   │
   ├─ ingest ......... download or follow the source; live: 6 s segments in a ring buffer
   ├─ transcribe ..... YouTube captions when available, otherwise Whisper
   │                   (Groq Whisper large-v3 turbo or local faster-whisper)
   ├─ analyse ........ audio and visual evidence, webcam detection, scene labels
   ├─ find clips ..... Story mode: AI reads the transcript in parts -> complete stories
   │                   Automatic mode: scored windows + AI judge + minimum score
   ├─ refine ......... sentence-aligned boundaries, setup/payoff, 15-120 s
   ├─ render ......... 9:16 framing or 38/62 gaming layout, captions, loudness
   │                   -> MP4 + SRT + poster + metadata
   └─ publish ........ review -> YouTube / Instagram (Rizamo) / export packages
```

## What you need

### Software

| Software | Required? | Why | Cost |
|---|---|---|---|
| Windows 10 or 11 | Yes | Studio, encrypted credential storage (DPAPI) | - |
| Python 3.11 or newer (3.12 recommended) | Yes | Runs Chopify | Free |
| FFmpeg (with ffprobe) | Yes | Reading, cutting and rendering video | Free |
| Git | Yes | Getting the code | Free |
| Node.js (LTS) | For YouTube links | yt-dlp needs it to read YouTube | Free |
| NVIDIA GPU + driver | Optional | Faster rendering (NVENC) and local Whisper | - |
| Ollama | Optional | Local AI judging, fully offline | Free |
| OBS Studio | Optional | Recording sources for live sessions | Free |
| Microsoft Edge or Google Chrome | For browser tests | Opening Studio; running the browser tests | Free |

### Keys and accounts

None of these is needed to start Chopify. Add the ones for what you use:

| Key or account | Needed for | Required? | Cost | Where it goes |
|---|---|---|---|---|
| **Groq API key** | Cloud transcription and AI clip judging | Recommended (or use Ollama + local Whisper) | Free plan | `.env` → `GROQ_API_KEY` |
| **YouTube Data API key** | Discovering gaming videos without signing in | Optional | Free (daily quota) | `.env` → `CHOPIFY_YOUTUBE_API_KEY` |
| **Google OAuth client (Desktop app)** | Publishing to your YouTube channel; discovery while signed in | For YouTube publishing | Free | Studio → YouTube panel (stored encrypted) |
| **Rizamo API key** | Publishing Reels to Instagram | For Instagram publishing | Free plan (2 accounts) | Studio → Settings → Publishing accounts (stored encrypted) |
| OpenRouter / Gemini / NVIDIA keys | Alternative AI providers | Optional | Free tiers with limits | `.env` |
| Meta, TikTok or X developer apps | Native publishing alternatives | Optional, advanced | Varies | Studio → Settings → Publishing accounts; see [docs/PUBLISHING.md](docs/PUBLISHING.md) |

How to get each one is explained in [Keys and accounts](#keys-and-accounts-what-where-how).

## Installation, step by step (Windows)

All commands are for **PowerShell**. Open it from the Start menu
(type "PowerShell").

### Step 1 - Install the prerequisites

Install them with `winget` (built into Windows 10/11), or download them from
the links below.

```powershell
winget install --id Python.Python.3.12
winget install --id Git.Git
winget install --id Gyan.FFmpeg
winget install --id OpenJS.NodeJS.LTS
```

- Python: <https://www.python.org/downloads/> - when using the installer, tick
  **"Add python.exe to PATH"**.
- Git: <https://git-scm.com/download/win>
- FFmpeg: <https://www.gyan.dev/ffmpeg/builds/> (the "full" build includes
  ffprobe)
- Node.js: <https://nodejs.org/> (LTS)

Optional:

```powershell
winget install --id Ollama.Ollama     # local AI (https://ollama.com/)
winget install --id OBSProject.OBSStudio
```

**Close PowerShell and open a new window** so the new programs are on your
PATH, then check them:

```powershell
py -3.12 --version     # Python 3.12.x
git --version
ffmpeg -version        # first line shows the version
ffprobe -version
node --version         # v20 or newer
```

If a command is "not recognized", the program is not on your PATH: reinstall
it, or restart Windows.

### Step 2 - Get the code

```powershell
cd $HOME
git clone https://github.com/sunilkumar8847/Chopify.git chopify
cd chopify
git checkout upgrade/chopify
```

### Step 3 - Create a virtual environment and install the Python packages

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install --upgrade pip
.venv\Scripts\python -m pip install -r requirements.txt
```

This installs yt-dlp, faster-whisper, OpenCV, NumPy, python-dotenv and the OCR
engine (see [requirements.txt](requirements.txt)). It takes a few minutes.

If PowerShell refuses to run scripts later, you do not need to "activate" the
environment: always call `.venv\Scripts\python` directly, as shown here.

### Step 4 - Create your `.env` file

```powershell
copy .env.example .env
notepad .env
```

Leave it as it is for now; you add keys in the next section. The defaults
keep Chopify free-only, with a $0 budget.

### Step 5 - Add an AI provider

Choose one (or both):

- **Groq (cloud, free plan, recommended)**: get a key as described in
  [Groq API key](#1-groq-api-key-recommended) and put it in `.env`.
- **Fully local**: install Ollama, then
  ```powershell
  ollama pull qwen2.5:3b
  ```
  and choose the local routes in Studio's **AI** panel. Local Whisper models are
  downloaded automatically the first time a video is transcribed.

### Step 6 - Start Studio

```powershell
.venv\Scripts\python dashboard.py
```

Studio opens in your browser at <http://127.0.0.1:8765>. Keep the PowerShell
window open while you use it; stop Studio with **Ctrl+C**.

- Another port: `.venv\Scripts\python dashboard.py --port 8770`
- Do not open a browser: `--no-browser`

### Step 7 - Check that everything works

1. In Studio, open the **AI** panel: the providers you configured show as
   available (keys appear masked, only the last 4 characters).
2. Paste a short local video path (a minute or two) into the source box and
   press **Find clips**. When candidates appear, select one and press
   **Export**. The rendered clip appears in the project's `clips` folder.

### Updating later

```powershell
cd $HOME\chopify
git pull
.venv\Scripts\python -m pip install -r requirements.txt
```

Restart Studio afterwards.

## Keys and accounts: what, where, how

**Rules for every key:** keys in `.env` stay on your computer (`.env` is
ignored by Git). Keys and sign-ins entered in Studio are stored encrypted with
Windows DPAPI in `%APPDATA%\Chopify`, never in the repository, project files,
logs or the browser. Studio only ever shows the last 4 characters. Never paste
a key into a chat, an issue or a commit. **Restart Studio after editing
`.env`.**

### 1. Groq API key (recommended)

- **What for:** transcription (Whisper large-v3 turbo) and the AI that finds
  and judges stories (GPT-OSS models).
- **Cost:** the free plan is enough. It has daily limits (for
  `openai/gpt-oss-20b`, about 200,000 tokens per day; a story pass over a
  30-minute video uses about 40,000). When a limit is reached, Chopify pauses
  that work and tells you; it never switches to a paid service.
- **How to get it:**
  1. Go to <https://console.groq.com/> and sign up (Google, GitHub or email).
  2. Open **API Keys** (<https://console.groq.com/keys>) → **Create API Key**,
     give it a name such as "Chopify", and copy it. It starts with `gsk_` and is
     shown only once.
  3. Recommended: in Groq Console → **Settings → Data Controls**, turn on
     **Zero Data Retention**.
- **Where to put it:** in `.env`:
  ```dotenv
  GROQ_API_KEY=gsk_your_key_here
  ```
- **How to use it:** restart Studio → **AI** panel → enable Groq. If you turned
  on Zero Data Retention, confirm it there: real recordings are only sent to
  Groq after that confirmation. Choose the routes, for example transcription
  `whisper-large-v3-turbo` and text `openai/gpt-oss-20b`. New projects use these
  routes.

### 2. Ollama (local AI, no key)

- **What for:** AI judging on your own computer, nothing sent anywhere.
- **How to set it up:** install from <https://ollama.com/> (or
  `winget install --id Ollama.Ollama`), then run `ollama pull qwen2.5:3b`.
- **How to use it:** Studio → **AI** panel → choose the local route. Chopify
  talks to Ollama at `http://127.0.0.1:11434` (change with
  `CHOPIFY_OLLAMA_HOST`). To use it only when the cloud provider is down, set
  `CHOPIFY_AI_LOCAL_FALLBACK=true` in `.env`.

### 3. YouTube Data API key (optional, for discovery)

- **What for:** **Discover gaming videos** (search and the Gaming chart)
  without connecting a channel. If your channel is connected (next section),
  discovery uses that sign-in instead and this key is not needed.
- **Cost:** free. Searches have their own daily quota (100 calls per Google
  Cloud project by default); Chopify counts them and caches results for an
  hour.
- **How to get it:**
  1. Open <https://console.cloud.google.com/> and sign in with a Google account.
  2. Create a project (top bar → project picker → **New project**), for
     example "Chopify".
  3. **APIs & Services → Library** → search **YouTube Data API v3** → **Enable**.
  4. **APIs & Services → Credentials → Create credentials → API key**. Copy it
     (it starts with `AIza`).
  5. Recommended: **Edit API key → API restrictions → Restrict key** → select
     **YouTube Data API v3** → Save.
- **Where to put it:** in `.env`:
  ```dotenv
  CHOPIFY_YOUTUBE_API_KEY=AIza_your_key_here
  ```
- **How to use it:** restart Studio → **Dashboard → Discover gaming videos**.

### 4. Google OAuth client (YouTube publishing)

Publishing needs your own Google Cloud OAuth client; Chopify does not ship
one. You can use the same Google Cloud project as above.

- **What for:** uploading clips to your YouTube channel, and discovery while
  signed in. Scopes requested: `youtube.upload` and `youtube.readonly`.
- **Cost:** free. Uploads have their own daily quota (100 calls per Google
  Cloud project by default), and Chopify adds its own daily upload limit.
- **How to get it:**
  1. <https://console.cloud.google.com/> → select (or create) your project.
  2. **APIs & Services → Library** → enable **YouTube Data API v3** (if not
     done already).
  3. **APIs & Services → OAuth consent screen** (also called *Google Auth
     Platform*): choose **External**, enter the app name (for example
     "Chopify") and your email, save. Under **Audience / Test users**, add the
     Google account that owns your YouTube channel.
  4. **APIs & Services → Credentials → Create credentials → OAuth client ID**:
     application type **Desktop app** → Create → **Download JSON**. You get a
     file named `client_secret_....json`. Keep it private.
- **Where to put it:** Studio → open a project → **YouTube** panel → enter the
  path of that JSON file → **Add client file** → **Connect YouTube channel** →
  sign in with the channel's account and allow access. Or from PowerShell:
  ```powershell
  .venv\Scripts\python youtube_auth.py client C:\path\to\client_secret_XXXX.json
  .venv\Scripts\python youtube_auth.py connect
  .venv\Scripts\python youtube_auth.py status
  ```
  After adding it, you can delete the downloaded JSON file; Chopify keeps an
  encrypted copy.
- **Good to know:** while the consent screen is in *Testing*, Google expires
  the sign-in after 7 days and Studio asks you to connect again. Google may
  show an "unverified app" warning for your own app: choose **Continue**. See
  [docs/YOUTUBE.md](docs/YOUTUBE.md) for quotas and limits.

### 5. Rizamo API key (Instagram publishing)

Chopify publishes Instagram Reels through **Rizamo**, whose free plan covers 2
social accounts with its API included and no card.

- **What for:** publishing a clip as an Instagram Reel from Share & Export.
- **Before you start:** your Instagram account must be a **Creator** (or
  Business) account: Instagram app → Settings → Account type and tools →
  Switch to professional account.
- **How to get it:**
  1. Sign up at <https://rizamo.com/> (no card). Create a profile if Rizamo
     does not create one.
  2. Rizamo web app → **Developers** → create an API key with the scopes
     `accounts:read`, `accounts:write`, `media:write`, `media:read`,
     `posts:write`, `posts:read`. It starts with `rz_live_` and is shown once:
     copy it.
- **Where to put it:** Studio → **Settings → Publishing accounts → Rizamo** →
  paste the key → **Save and validate**. Chopify checks it with Rizamo before
  saving it encrypted.
- **How to use it:**
  1. Press **Connect Instagram**. A Rizamo link opens (valid for 30 minutes):
     authorize in Rizamo's and Instagram's own screens and choose one account.
  2. Back in Chopify, press **Refresh accounts**. Settings shows the handle,
     the account count (maximum 2) and the free-plan status.
  3. Publish from **Share & Export** (see [Publish and share](#publish-and-share)).
- **Staying free:** Chopify refuses to connect a third account or to publish if
  Rizamo reports anything that would be charged. Do not add a payment card in
  Rizamo, and do not add accounts in Rizamo's web app beyond 2. Reels must be
  3 s to 15 min and at most 300 MB. Full details and recovery rules:
  [docs/PUBLISHING.md](docs/PUBLISHING.md).

### 6. TikTok and X

No key is needed: TikTok and X use **manual export packages** (video, caption,
cover and instructions) that you post yourself from the app or website. Native
API publishing for Instagram (Meta app), TikTok and X exists for advanced
setups and needs your own developer apps; see
[docs/PUBLISHING.md](docs/PUBLISHING.md) before enabling any of it.

### 7. Other AI providers (optional)

| Provider | Get a key | `.env` setting | Note |
|---|---|---|---|
| OpenRouter | <https://openrouter.ai/keys> | `OPENROUTER_API_KEY` | Only models with a zero-data-retention endpoint receive real recordings |
| Google Gemini | <https://aistudio.google.com/apikey> | `GEMINI_API_KEY` | Free tier: synthetic test data only (Google may use free-tier content) |
| NVIDIA API Catalog | <https://build.nvidia.com/> | `NVIDIA_API_KEY` | Trial: synthetic test data only |

See [docs/AI.md](docs/AI.md) for providers, privacy rules and routes.

## Configuration reference

All settings live in `.env` next to `dashboard.py` (template:
[.env.example](.env.example)). A Windows environment variable with the same
name overrides `.env`. Restart Studio after a change.

| Setting | Default | Meaning |
|---|---|---|
| `GROQ_API_KEY` | empty | Groq key (cloud Whisper and AI) |
| `OPENROUTER_API_KEY`, `GEMINI_API_KEY`, `NVIDIA_API_KEY` | empty | Optional AI providers |
| `CHOPIFY_YOUTUBE_API_KEY` | empty | YouTube Data API key for discovery without signing in |
| `CHOPIFY_AI_FREE_ONLY` | `true` | Only free models and plans are used |
| `CHOPIFY_AI_ALLOW_PAID` | `false` | Paid AI calls are refused |
| `CHOPIFY_AI_DAILY_BUDGET_USD` | `0` | Daily AI spending ceiling |
| `CHOPIFY_AI_MONTHLY_BUDGET_USD` | `0` | Monthly AI spending ceiling |
| `CHOPIFY_AI_LOCAL_FALLBACK` | `false` | Use local models when the cloud provider fails |
| `CHOPIFY_GROQ_PLAN` | `free` | Your Groq plan: `free` or `developer` |
| `CHOPIFY_OLLAMA_HOST` | `http://127.0.0.1:11434` | Address of Ollama |
| `CHOPIFY_ENCODER` | `auto` | Video encoder: `auto`, `nvenc` (NVIDIA) or `x264` (CPU) |
| `CHOPIFY_MODELS` | `models` folder | Where downloaded vision models are kept |
| `CHOPIFY_CONFIG` | `%APPDATA%\Chopify` | Folder for sign-ins, publishing settings and queues |
| `CHOPIFY_LOG_DIR` | `logs` folder | Where logs are written |

The `.env` values for spending are ceilings: Studio's AI settings can be
stricter, never looser.

## Using Chopify

### Clip a video

1. Paste one or more local file paths or links (YouTube watch, `youtu.be`,
   Shorts or a direct media URL) into the source box - one per line - and press
   **Find clips**. **Check source** tells you first whether a link is a normal
   video, a live stream or an upcoming stream.
2. Chopify transcribes the video and finds story candidates. Review them: watch
   each one, edit titles, times and captions, or pick a caption style.
3. Press **Export** to render the selected clips (MP4 + SRT + poster +
   metadata) into the project's `clips` folder.

Project settings → **How clips are found** switches between **Story-based**
(default) and **Automatic score**.

### Gaming streams (stacked layout)

Choose the **9:16** aspect with the **single** layout. If the video has a
streamer webcam, every clip is rendered with the streamer on top and the whole
gameplay below - nothing else to set. If a clip reports that the webcam was not
found, mark the facecam region in the project and export again.

### Run live sessions

1. In OBS, record to **MKV** (or FLV/TS) into a folder of its own; one folder
   per OBS instance.
2. Studio → **Dashboard → Live sessions**: choose **OBS output folder** and the
   folder (or **SRT** with `srt://0.0.0.0:9000?mode=listener`, or a **direct
   media URL / YouTube live link**), give it a name and press **Start live
   session**. Up to five sources run at once.
3. Candidates and their state appear in the panel; clips land in the session's
   `clips` folder.

### Discover gaming videos

Studio → **Dashboard → Discover gaming videos**: type a game (for example
"GTA 6"), optionally tick **Live now**, choose the order and your region, and
press **Search YouTube** - or **Popular gaming** for YouTube's chart. **Add to
list** saves the link to your watch list.

### Publish and share

1. Open **Share & Export**, choose a clip and the destinations (YouTube,
   Instagram, TikTok, X).
2. Adjust each platform's title, caption and settings.
3. Press **Publish…**, review every post, then **Publish**. Nothing is sent
   before this confirmation.
4. Follow each destination's status: **Published** (with the post link),
   **Failed** (with the reason), or **Publication status unknown** (check the
   account; **Check again** only reads the status and never posts again).
5. TikTok and X produce **export packages**: open the package folder and follow
   its instructions to post.

For YouTube you can also publish one clip with **Publish…** on an exported
clip, or turn on **Auto-publish…** for a project (choose channel, visibility,
made-for-kids, region, templates, daily limit and minimum score, then tick the
consent box). **Turn off auto-publish** withdraws anything not yet uploading, also clips that wait for a retry.

### Manage projects and storage

Use the **⋯** menu next to a project to rename it, open its folder, view its
storage or delete it. The **Storage** panel cleans up supporting files of
projects whose clips are uploaded and verified - final clips stay.

## Command line

```powershell
# clip a local file (or a YouTube link) into .\clips
.venv\Scripts\python chopify.py path\to\video.mp4 --aspect 9:16

# all options
.venv\Scripts\python chopify.py --help
```

See [docs/CLI.md](docs/CLI.md) for every flag.

## Testing

```powershell
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest -q
```

The suite has about 1,600 tests: unit, integration (real FFmpeg renders) and
real-browser tests (Edge or Chrome, headless). The full run takes a while; on
a machine with limited memory, run it one module at a time:

```powershell
Get-ChildItem tests\test_*.py | ForEach-Object { .venv\Scripts\python -m pytest $_.FullName -q }
```

Useful single modules: `tests\test_gaming_composite.py` (gaming layout),
`tests\test_longform_stream.py` (stream layouts), `tests\test_rizamo.py`
(Instagram publishing). `tools\` contains longer harnesses for crash recovery,
five-source stress testing and Studio start-up checks.

## Troubleshooting

| Problem | Fix |
|---|---|
| `ffmpeg` / `node` / `py` "is not recognized" | Open a new PowerShell window after installing; check the program is on PATH |
| Studio does not open | Open <http://127.0.0.1:8765> yourself; if the port is busy, start with `--port 8770` |
| "Add your … API key" or a provider shows unavailable | Check the key in `.env` (no spaces or quotes), then restart Studio |
| Groq says the limit is reached | Free-plan daily limit: wait for the reset, or switch the route to local |
| YouTube links fail to download | Install Node.js, then update yt-dlp: `.venv\Scripts\python -m pip install -U yt-dlp yt-dlp-ejs` |
| Rendering fails with an NVENC error | Set `CHOPIFY_ENCODER=x264` in `.env` and restart Studio |
| YouTube asks to connect again | Normal every 7 days while the consent screen is in *Testing* |
| A gaming clip says the webcam was not found | Mark the facecam region in the project, then export again |
| Instagram publish refused | Read the reason in Share & Export; see [docs/PUBLISHING.md](docs/PUBLISHING.md) |

More in [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md). Logs are in the
`logs` folder and in each project's `job.log`.

## Tech stack and project layout

- **Python 3.11+** (tested on 3.12), standard-library HTTP server for Studio,
  vanilla JavaScript front end
- **FFmpeg / ffprobe** for media, **yt-dlp** (with Node.js) for YouTube
- **faster-whisper**, **Ollama** (optional, local), **Groq** (optional, cloud)
- **OpenCV / NumPy** for visual analysis and the gaming layout, **RapidOCR**
  for scene text
- **SQLite** for the scheduler, live segment indexes and the AI usage ledger

```
dashboard.py          Chopify Studio (local web app and HTTP API)
chopify.py            command-line interface
projects.py           project pipeline (transcribe -> find clips -> render)
scheduler.py          five-source persistent scheduler
story.py              story-based clip selection
score_clips.py        automatic scoring mode
highlights.py         AI judging of clip candidates
boundaries.py         sentence-aligned clip boundaries
render_clips.py       rendering, framing, captions and the stacked gaming layout
gamelayout.py         webcam detection, streamer and gameplay framing
framing.py            face-aware framing
live_ingest.py        live sessions and ring buffers
live_clipper.py       continuous live clipping
scenes.py             gameplay scene classification (observation mode)
discovery.py          YouTube gaming discovery (Data API)
youtube_upload.py     YouTube upload queue
publish_consent.py    consent-based auto-publish
share.py              Share & Export
publishing/           Instagram (Rizamo and Meta), TikTok, X: jobs and credentials
project_admin.py      titles, rename and safe deletion
storage.py            storage overview and cleanup
ai/                   AI Gateway, policy, usage ledger and providers
assets/studio/        Studio front end (HTML, CSS, JavaScript)
docs/                 detailed documentation
tests/                automated tests (unit, integration and browser)
tools/                test harnesses and helper scripts
```

## Documentation

| Document | About |
|---|---|
| [docs/WORKFLOWS.md](docs/WORKFLOWS.md) | Day-to-day workflows in Studio |
| [docs/AI.md](docs/AI.md) | AI Gateway, providers, privacy and spending controls |
| [docs/YOUTUBE.md](docs/YOUTUBE.md) | YouTube connection, publishing, quotas |
| [docs/PUBLISHING.md](docs/PUBLISHING.md) | Instagram (Rizamo), TikTok, X and YouTube publishing |
| [docs/SHARING.md](docs/SHARING.md) | Share & Export and export packages |
| [docs/CAMPAIGNS.md](docs/CAMPAIGNS.md) | Campaign workflow: requirements, discovery, branding, compliance |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Pipeline, scheduler and live system |
| [docs/STORAGE.md](docs/STORAGE.md) | Storage and cleanup rules |
| [docs/CLI.md](docs/CLI.md) | Command-line reference |
| [docs/COMPLIANCE.md](docs/COMPLIANCE.md) | YouTube access and policy notes |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | Common problems and fixes |

## Security and responsible use

- Never commit `.env`, `client_secret_*.json` or anything from
  `%APPDATA%\Chopify`. They are ignored by Git; keep it that way.
- If a key was ever exposed, revoke it in the provider's console and create a
  new one.
- Only clip and publish videos you own or are allowed to use. Downloading from
  YouTube is subject to YouTube's Terms of Service; see
  [docs/COMPLIANCE.md](docs/COMPLIANCE.md). Follow each platform's rules
  when posting.

## Credits and license

Chopify was originally created by [mehbul](https://github.com/mehbul) as
[`mehbul/chopify`](https://github.com/mehbul/chopify). This version builds on
that project and extends it substantially - the AI Gateway, story-based
clipping, live ingestion and live clipping, the five-source scheduler,
discovery, the stacked gaming layout, multi-platform publishing and project
management.

Licensed under the terms in [LICENSE](LICENSE).
