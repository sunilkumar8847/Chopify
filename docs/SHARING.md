# Share & Export

**Share & Export** (left rail, or `#share` / `#share/<project id>`) is one
place to send a rendered clip to YouTube, Instagram, TikTok and X. From a
project, press **Share & export…** on a clip or **Share & export clips ↗**
above the rendered clips.

1. **Choose a clip**: a project, then one of its rendered clips.
2. **Choose destinations**: any combination of the four. Each card shows the
   connected account and whether Chopify can publish there now (or what is
   missing: configuration, platform approval, eligibility).
3. **Post text & settings**: common title, caption and hashtags (filled from
   the clip's YouTube draft or a rule-based suggestion, no AI call), then each
   platform's own text and options, with that platform's character counter.
4. Either:
   * **Publish…**: review every post (account, text, settings, X cost) and
     confirm. Each destination is published through its official API as a
     separate job - see [PUBLISHING.md](PUBLISHING.md); or
   * **Export packages** (manual fallback): files to post yourself on
     Instagram, TikTok or X. A package is never a published post.

Each destination is handled on its own; if one fails, the others are kept and
the failure is shown with its reason.

## Manual export packages

| Destination | Direct publishing | Manual export package |
|---|---|---|
| YouTube | Through the existing upload queue (Publish…, or **Upload details…** for the existing dialog) | - |
| Instagram | Instagram API (Reels), see PUBLISHING.md | Caption, hashtags, cover, metadata, instructions |
| TikTok | Draft upload to your inbox (Direct Post only for audited public apps) | Same |
| X | X API v2, see PUBLISHING.md | Post text, hashtags, cover, metadata, instructions |

A package lives in `<project>/share/<clip>/<platform>/`:

- `caption.txt` (`post.txt` for X): the text to paste, hashtags at the end
- `cover.png`: the clip's poster, for the cover or thumbnail
- `post.json`: metadata (video path, duration, size, resolution, text, warnings)
- `README.txt`: step-by-step upload instructions

The video is the rendered clip itself (`clips/<clip>.mp4`). It is reused for
every platform, never re-rendered or copied; **Video ↓** downloads it.

## Package statuses

Not prepared · Preparing · Ready to upload · Uploading · Published · Failed ·
Needs attention. (Publishing jobs have their own statuses, see
[PUBLISHING.md](PUBLISHING.md#statuses).)

- **Published** appears only when a platform confirmed a post (a YouTube
  upload with its URL, or a publishing job confirmed by the platform's API).
- A package is **Ready to upload**, never Published: Chopify cannot see what
  you post. **Needs attention** means a platform rule below was not met; the
  package is still written and your text is never shortened for you.
- If storage cleanup removed a package, it reads *Not prepared* again;
  prepare it again. The share history (`share/share.json`) is kept.

## Platform rules Chopify checks

Only each platform's own documented limits, applied only to that platform:

- **Instagram**: caption up to 2,200 characters, 30 hashtags, 20 @mentions
  ([Instagram Graph API, IG User Media](https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media/)).
  Meta does not define the unit, so Chopify counts UTF-16 units: an emoji
  counts 2, never less than the real count.
- **TikTok**: caption up to 2,200 UTF-16 units
  ([TikTok Content Posting API, Direct Post](https://developers.tiktok.com/doc/content-posting-api-reference-direct-post)):
  an emoji counts 2, a family emoji 11.
- **X** (standard accounts): post text up to 280 weighted characters
  ([counting characters](https://docs.x.com/fundamentals/counting-characters)).
  The text is NFC-normalized; Latin, common punctuation and Indian scripts
  (Devanagari, Tamil, Bengali, Gurmukhi…) count 1 per code point; CJK and
  other characters 2; every emoji 2 however it is composed (skin tones, ZWJ
  families, flags, keycaps); a link 23. A domain without `https://` is counted
  as the larger of 23 and its length. Video posts up to 20 min and 8 GB
  ([X media](https://docs.x.com/x-api/media/introduction); 2 min 20 s and
  512 MB is the limit for Direct Message videos, not posts). X Premium allows
  longer posts and videos; Chopify does not assume an account has it.

The Studio page and `share.py` count identically (a test compares them).
- **YouTube**: the existing upload rules (title 100 characters, description
  5,000 bytes).

The rules live in one place, `share.py` (`PLATFORMS`), with the source of
each.

## History

**Upload & export history** lists YouTube uploads from the upload queue and
every prepared package, newest first. Campaign publishing and submission
tracking stay in **Campaigns → Production** and are unchanged.
