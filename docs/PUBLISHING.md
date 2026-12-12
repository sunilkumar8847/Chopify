# Publishing to YouTube, Instagram, TikTok and X

Share & Export → choose a clip → choose destinations → adjust each platform's
text and settings → **Publish…** → review every post → **Publish**. Each
destination is a separate job: one failing never undoes another. A platform is
shown as **Published** only when its API confirmed the post (with its ID, and
its URL when the platform gives one). **Export packages** remains as the manual
fallback (files to post yourself); it is never shown as published.

Chopify uses only official APIs. It never stores passwords, automates a
browser, scrapes or uses unofficial endpoints, and it adds no watermark.

## Zero-cost mode: Instagram through Rizamo, TikTok and X as manual exports

Default routes: **Instagram → Rizamo**, **TikTok → manual export**, **X →
manual export**, **YouTube → your YouTube account** (unchanged). The native
Instagram adapter stays available as an alternative (Settings → Publishing
accounts → Publishing routes). X's native adapter needs zero-cost mode off.
TikTok is never published through Rizamo, and its native draft upload is
disabled in this version (see *TikTok* below). A queued job keeps the route it
was queued with, and the server refuses a route that is no longer allowed: it
never falls back to another automated route.

### What the free plan includes (read Dec 7, 2026)

* [Pricing](https://rizamo.com/pricing/): "Free for 2 social accounts, with
  unlimited posts, profiles, seats and agents, and the API and MCP included.
  No card."
* [Terms §13](https://rizamo.com/legal/terms/): the first 2 accounts are free,
  and "Accounts connected with a link from the API or MCP are charged to your
  plan ... when they connect". **A third account is billed, not refused.**
* [Accounts API](https://docs.rizamo.com/api/accounts/list): each account's
  `billing` is `active` ("covered by the plan"; on the free plan, one of the 2
  free accounts), `awaiting_payment` (a third account starts a paid plan) or
  `paused`. Rizamo documents no other value.
* [Limits](https://docs.rizamo.com/limits): 600 API calls/min, 120 writes/min
  per team. No sandbox: every key works on real accounts.
* The terms allow Rizamo to change or end the free plan "with reasonable
  notice" and forbid "creating several Teams to stay within the free plan".

Chopify's cost guard (server side, in `publishing/rizamo.py`):

* a connect link is created only for Instagram, one account, and only when
  Rizamo reports fewer than 2 accounts in the team (Chopify asks Rizamo first);
  renewing a lost login (`connectionId`) adds no account and is allowed;
* nothing is uploaded, created or published unless the team has at most 2
  accounts and every account's `billing` is exactly `active`; a missing or
  unknown value counts as chargeable. This is read from Rizamo again right
  before the upload, before the post is created and before the publish request;
* X and TikTok are never sent to Rizamo; X's native adapter refuses to run in
  zero-cost mode even for a job already in the queue.

Chopify cannot stop someone from adding a third account in Rizamo's own web
app. If you can, set the team's cap for charged accounts to 0 in Rizamo, and
never add a payment card. A TikTok account already connected in Rizamo still
counts toward the 2 free accounts; Chopify never publishes to it.

### Connect your Instagram account

1. Sign up at <https://rizamo.com/> (no card). Create a profile if Rizamo
   does not create one.
2. Rizamo web app → *Developers* → create an API key (it starts with
   `rz_live_` and is shown once). It needs the scopes `accounts:read`,
   `accounts:write`, `media:write`, `media:read`, `posts:write`, `posts:read`.
   To let Chopify's *Disconnect* button remove an account, a team owner must
   allow the key to remove accounts; otherwise remove it in Rizamo's web app.
3. Chopify: Settings → Publishing accounts → Rizamo → paste the key → **Save
   and validate**. Chopify checks it with `GET /v1/profiles` before saving
   it in the DPAPI vault; Settings shows only its last 4 characters.
4. **Connect Instagram**: a Rizamo connect link opens. Switch your account to
   Creator in Instagram first, authorize in Rizamo's and Instagram's official
   screens (choose only one account), then press **Refresh accounts** in
   Chopify. Rizamo's link is valid for 30 minutes.
5. Settings shows the account's handle, the account count (max 2) and the
   free-plan status.

### Video limits (Rizamo's Instagram channel page)

Reels: 3 s to 15 min, up to 300 MB, H.264 or HEVC with AAC audio, caption up
to 2,200 characters, up to 100 posts per account in 24 h. Chopify never trims
a clip: a clip outside these limits is refused before upload, with the manual
export as the alternative. Rizamo may convert a video to a supported codec at
publish time; "its length cannot change".

### Publishing, step by step

Review → **Publish** (nothing is sent before that confirmation). One job:

1. **The review is a server record.** Opening the review asks Studio's server
   for it: the server reads the account from Rizamo (never from the browser),
   runs the checks, hashes the clip, and keeps a record (platform, account,
   options, project, clip, SHA-256) under a random token valid once, for 15
   minutes. **Publish** must send that token: the server rejects an unknown,
   used or expired token, another clip, a changed clip file, an added
   destination or changed settings, and an Instagram account in Rizamo that is
   no longer the reviewed one. The job stores the reviewed account ID
   (`locked_account_id`); option values for the route or the account sent by
   the browser are discarded. Rizamo destinations cannot be published
   without a review.
2. **Upload** (only the selected rendered clip): `POST /v1/media` → PUT to
   Rizamo's signed links (no API key on them) → `GET /v1/media/{id}` until
   `ready`. Before it, Chopify checks the locked account: still in Rizamo,
   an Instagram account, in the configured profile, `connected` or
   `expiring`, billing `active`, and the team within the free plan.
3. **Post**: `POST /v1/posts/validate`, then (same checks first)
   `POST /v1/posts` as a draft for the locked account. Drafts never go out.
4. **Publish**: (same checks first) `POST /v1/posts/{id}/publish` for that
   draft, then `GET /v1/posts/{id}` until the target is `published` (Chopify
   records Rizamo's post ID and the post URL) or `failed`.

**Media recovery.** Only errors a new upload can fix start one, with a new
media ID and a new `Idempotency-Key` (`...-media-2`, `...-media-3`):

| What happened | What Chopify does |
|---|---|
| Upload link expired or gone (403, 404, 410) | new upload, at most 3 in all |
| Rizamo marks the media `failed` | one new upload; a second `failed` stops (the file itself is the problem) |
| Upload plan does not match the clip size | new upload |
| Rate limit (429) | waits (`Retry-After`), same upload |
| Timeout or server error (408, 5xx) | same upload again (the same key returns the same links) |
| Link refused authentication (401) | stops: nothing is uploaded again by itself |
| Invalid request or file (400, 411, 413, 415, 422, other 4xx) | stops: uploading the same file cannot fix it |

A stop means the job fails with "nothing was posted" (publishing it again
later is allowed) and the manual export package as the alternative. Media
recovery only happens before a post exists: an uncertain publication never
starts a new upload.

**Duplicate protection, also after Rizamo's 24-hour idempotency window.**
Every POST carries a key derived from the job, but Rizamo keeps answers only
24 hours and never keeps 5xx, 409 or 429 answers, so Chopify does not rely on
keys alone.

What Rizamo documents, and what Chopify does with it:

* `POST /posts/{id}/publish`: "Every target that is not live goes out now,
  failed ones included ... Targets whose result is `unknown` are left alone:
  check the network first." So a target that is pending (draft) or failed is
  sent out by the call, a published one is not, an unknown one is left alone.
  Rizamo does not say what the call does to a target that is still
  `publishing`, so Chopify never calls it then.
* The idempotency rules (docs.rizamo.com/errors, *Retries*): the same request
  with the same key within 24 hours gets the first answer and "a post is not
  created a second time". 5xx, 409 and 429 answers are not kept, and "a repeat
  also runs the request again when the first one is still running after 5
  minutes". Nothing says a 409 or 429 means the request had no effect.
* `GET /posts` has no documented consistency: a new post may not be in the
  list yet.

The rules that follow:

* the job saves each step before the next one (`post_requested`, `post_id`,
  `publish_sent`), and publishing is only ever sent for the post ID the job
  holds. No uncertain outcome is ever retried with a new post.
* **Lost answer to `POST /posts`** (no answer, 5xx, 409, 429): Chopify looks
  for the post (`GET /v1/posts`, matching this job's media ID) and uses it if
  found. If not, it sends the same request with the same key, but only within
  23 hours of the first one. After that it stops: the job needs your
  attention (check Rizamo's Posts for a draft of the clip, then cancel the
  job). Empty lookups alone never create a post.
* **Publish is sent once.** No answer, a 5xx, any 409 or a 429 on publish is
  an uncertain outcome: the request is never sent again by itself, and only
  the post's status decides. A clear refusal (other 4xx) is *Failed*, and your
  **Retry** uses a new key so the kept refusal is not replayed.
* After publishing, by target status:
  * `publishing` → keeps checking;
  * `published` → *Published*;
  * `failed` → *Failed*, final. Rizamo defines `failed` as "Not published:
    `error` says why", but does not say it checks Instagram before marking a
    target failed, and its publish call "also sends every `failed` target
    again" with no documented duplicate check. So there is no **Retry**, the
    server refuses one, and publishing the same clip to the same account
    again returns this job (also after Cancel). Check the account and
    Rizamo's Posts; if the post is not there, use the manual export package.
    (Rizamo's `GET /v1/network-posts` lists posts found on the account
    "within the hour", whoever made them; Chopify does not use it as proof
    of absence.)
  * `unknown` → **Publication status unknown**;
  * still `pending` with the post a draft after 12 checks (the request may not
    have arrived, or may still be running) → **Publication status unknown**:
    publish the draft from Rizamo's web app if it is not out, then **Check
    again**.
* once the publish request was sent, the job is *committed*: any later error,
  crash or exhausted retry makes it **Publication status unknown**, never
  *Failed*. Its post ID is kept, it cannot be cancelled, and publishing the
  same clip to the same account returns this job instead of a new post.
* **Check again** only reads the post. There is no button that posts again:
  a post missing on Instagram is not proof that the request failed. If the
  post is really not on the account, post the clip from the manual export
  package.

**Remaining risk.** Because 5xx answers are not kept, if Rizamo made the post
but answered with a 5xx and its list did not show the post yet, the same-key
request runs again and a second *draft* exists. It is never published (only
the post ID the job holds is), but you may see it in Rizamo's Posts and can
delete it. A second public Reel needs a publish call on a second post, which
Chopify never makes for one job.

### TikTok

TikTok is a manual export. Chopify prepares the video, caption, cover and a
README with step-by-step upload instructions (tiktok.com/upload or the app),
and you post it yourself. The server refuses every automated TikTok job: a
route set to Rizamo (including an older saved setting), a job tagged for
Rizamo and the native draft upload. The native adapter's code stays, but
`TIKTOK_NATIVE_ENABLED` in `publishing/service.py` is `False` and Settings
cannot change it. Enable it only after TikTok has approved your own app for
the Content Posting API and its intended-use rules are shown to allow your
use. The reason:

* TikTok's [Content Sharing Guidelines](https://developers.tiktok.com/doc/content-sharing-guidelines)
  (Direct Post → Intended Use) list as not acceptable: "A utility tool to help
  upload contents to the account(s) you or your team manages."
* Rizamo's [Acceptable Use Policy](https://rizamo.com/legal/acceptable-use/)
  §3: "If a Network would not allow something directly, do not do it through
  Rizamo." Rizamo has not confirmed that a privately run tool may post to its
  owner's TikTok through its API.

### Compliance findings

* Rizamo's terms define a *Customer Application* as one "you build on the
  Service and offer to others". Chopify used by you for your own accounts is
  not offered to others; the general rules apply: business/professional use
  (§3), keys stay in your organisation and are not embedded in code on End
  Users' devices (§6; Chopify keeps the key server-side in Studio, never in
  the browser), rate limits, no scraping, and the networks' own rules (§7).
* The Acceptable Use Policy forbids mass posting of the same content across
  many accounts and getting around limits; Chopify posts one clip per account
  only after you confirm.

## Capability matrix (checked against the official docs, Dec 2026)

| Platform | Official API | Authentication | Video upload | Publish endpoint | Account requirements | App review | Cost |
|---|---|---|---|---|---|---|---|
| YouTube | YouTube Data API v3 | OAuth 2.0 (Desktop app, PKCE, loopback) | Resumable `videos.insert` (existing queue) | same | A YouTube channel | Google verification only for apps used by others; your own unverified app works for your account (7-day refresh tokens in "Testing") | Free; quota 100 uploads/day (default) |
| Instagram | Instagram API with **Unified Login** (new Meta apps) or with Instagram Login (older apps) | Unified: Facebook Login for Business + configuration ID, HTTPS redirect (pasted back) or a Dashboard token. Instagram Login: OAuth on Studio's loopback or a Dashboard token | Unified: resumable upload to `rupload.facebook.com` (no hosting). Instagram Login: Meta fetches a public HTTPS URL → Chopify's media hosting | `POST /{ig-user-id}/media` (REELS) → status → `POST /{ig-user-id}/media_publish` | Instagram **professional** account (Business or Creator); Unified: app owned by a business portfolio | Standard Access: accounts with a role on your app. Others: **Advanced Access (App Review)** | Free API; Instagram Login: you pay for your own storage bucket |
| TikTok | Content Posting API | OAuth 2.0 Login Kit for Desktop (PKCE with a **hex** SHA-256 challenge, `127.0.0.1` redirect with a port) | Chunked `FILE_UPLOAD` (5–64 MB chunks) | Draft: `/v2/post/publish/inbox/video/init/`; Direct: `/v2/post/publish/video/init/`; status: `/v2/post/publish/status/fetch/` | Any TikTok account (unaudited apps: private accounts only for Direct Post) | Content Posting API must be approved for your app; **Direct Post public posting requires TikTok's audit**; unaudited: private-only, ≤5 users/24 h | Free API |
| X | X API v2 | OAuth 2.0 Authorization Code + PKCE | Chunked `POST /2/media/upload/initialize`, `/{id}/append`, `/{id}/finalize`, status | `POST /2/tweets` with `media.media_ids` | Any X account (post text 280 weighted chars and video ≤20 min / 8 GB without Premium) | Developer account + app in the X Developer Console | **Pay-per-use**: $0.015 per post created (pricing page, Dec 2026); media upload has no separate listed price; credits are bought in the Developer Console |

Sources: [Instagram API with Instagram Login](https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/),
[content publishing](https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/content-publishing/),
[IG User Media](https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media/),
[TikTok Content Posting API](https://developers.tiktok.com/doc/content-posting-api-get-started),
[TikTok content sharing guidelines](https://developers.tiktok.com/doc/content-sharing-guidelines),
[X OAuth 2.0](https://docs.x.com/fundamentals/authentication/oauth-2-0/authorization-code),
[X chunked media upload](https://docs.x.com/x-api/media/quickstart/media-upload-chunked),
[X pricing](https://docs.x.com/x-api/getting-started/pricing).
The TikTok developer pages could not be opened directly from this
environment; their content was read through search results of those same
official pages. Check them when you set up your app.

## What Chopify can do for you today

| | Status in Chopify | What it needs from you |
|---|---|---|
| YouTube | Works (existing queue) | Your Google OAuth client + channel (Settings → YouTube account) |
| Instagram (Unified Login) | Implemented (added Dec 2026); sign-in and publishing tested against Meta's documented requests, not yet against a live Meta app | A business-type Meta app owned by a business portfolio, a configuration ID, an HTTPS redirect URL, a professional account with a role on the app |
| Instagram (Instagram Login) | Implemented; works once configured | A Meta app with Instagram Login, a professional account with a role on it, and media hosting |
| TikTok draft upload | Implemented; works once TikTok approves your app's Content Posting API (`video.upload`) | A TikTok developer app approved for the Content Posting API |
| TikTok Direct Post | Implemented but **disabled**: Chopify, used to post to your own or your team's accounts, does not meet TikTok's intended-use rule for Direct Post | Only for a public product that passed TikTok's audit (Settings checkbox) |
| X | Implemented; works once configured | An X developer app (OAuth 2.0) and API credits |

## Where credentials are stored

App IDs, client secrets, storage keys and account tokens are saved in
`%APPDATA%\Chopify\publishing\*.bin`, encrypted with Windows DPAPI for your
Windows user (the same protection as the YouTube sign-in). They never go into
project files, share packages, logs, URLs, the browser or Git. Settings shows
secrets masked (last 4 characters); a secret field left empty keeps the saved
value. Publishing jobs (`%APPDATA%\Chopify\publishing\jobs.json`) hold no
tokens. **Never paste secrets into chat or any file in the repository** -
only into Settings → Publishing accounts.

OAuth sign-ins use a single-use `state` (expires after 10 minutes) and PKCE
(TikTok, X). The redirect is Studio's own address,
`http://127.0.0.1:<port>/oauth/<platform>/callback`; Studio only answers on
127.0.0.1. Keep Studio on the same port (8765 by default) as the address you
registered. Exact addresses with the default port:

* TikTok: `http://127.0.0.1:8765/oauth/tiktok/callback`
* X: `http://127.0.0.1:8765/oauth/x/callback`
* Instagram Login: `http://127.0.0.1:8765/oauth/instagram/callback`
* Instagram Unified Login: your own HTTPS URL (Meta requires HTTPS); you
  paste the address you land on back into Studio.

## Instagram

Meta offers two official setups for publishing. Chopify supports both; pick
the one your Meta app offers.

| | Unified Login (new Meta apps) | Instagram Login (older Meta apps) |
|---|---|---|
| Meta's name | Instagram API with Unified Login | Instagram API with Instagram Login |
| Sign-in | Facebook Login for Business with a **configuration ID** (you can sign in with Instagram or Facebook in Meta's dialog) | Business Login for Instagram |
| Redirect | an **HTTPS** URL you control, saved in the configuration | Studio's `http://127.0.0.1:8765/oauth/instagram/callback` |
| API host | `graph.facebook.com` | `graph.instagram.com` |
| Video upload | straight to Meta (`upload_type=resumable`, `rupload.facebook.com`): **no media hosting** | Meta fetches a public HTTPS link: **media hosting required** |
| Token | Business Integration System User token; expiry chosen in the configuration (default: never) | 60-day token, refreshed by Chopify |
| Permissions | `instagram_basic`, `instagram_content_publish` (set in the configuration) | `instagram_business_basic`, `instagram_business_content_publish` |
| Account | Instagram professional account (Business or Creator); **no Facebook Page needed**; the app must be owned by a business portfolio | Instagram professional account (Business or Creator) |

Meta's overview calls Unified Login "the recommended setup for new
integrations" and says new business-type apps use Facebook Login for
Business automatically. Its pages do not say that Instagram Login was
withdrawn, so existing apps and existing Chopify connections keep working.
A connected account keeps the setup it was connected with, even if you
change the login method in Settings.

Sources: [Unified Login overview](https://developers.facebook.com/documentation/instagram-platform/instagram-api-with-unified-login),
[get started](https://developers.facebook.com/documentation/instagram-platform/instagram-api-with-unified-login/get-started),
[authentication](https://developers.facebook.com/documentation/instagram-platform/instagram-api-with-unified-login/authentication),
[content publishing](https://developers.facebook.com/documentation/instagram-platform/content-publishing),
[Business Login for Instagram](https://developers.facebook.com/documentation/instagram-platform/instagram-api-with-instagram-login/business-login)
(read Dec 7, 2026).

### Unified Login (new Meta apps)

1. **Account**: switch your Instagram account to a professional account
   (Business or Creator) in the Instagram app.
2. **Meta app**: <https://developers.facebook.com/apps> → Create app →
   *Business* type, owned by your **business portfolio** (the Unified Login
   tab only appears for apps owned by a business portfolio). Use case
   *Manage messaging & content on Instagram* → *Customize* → *API setup with
   Unified login*.
3. **Configuration**: *Create new configuration*. Include your Instagram
   account as an asset and at least `instagram_basic` and
   `instagram_content_publish` (Meta's default configuration also lists
   messaging, comments and ads permissions; Chopify uses only these two).
   Choose the token expiration. Under **Redirect URL** enter an HTTPS URL you
   control, for example a page on your own website; any page works, Chopify
   only needs the address Meta sends you to. Save, then copy the
   **configuration ID**.
4. Note the **Meta App ID** and **App secret** (App settings → Basic).
5. In Chopify: Settings → Publishing accounts → Instagram → Login method
   *Unified Login* → Meta App ID, Meta App secret, Configuration ID, HTTPS
   redirect URL → **Save** → **Connect**. Sign in in Meta's dialog, choose
   your business portfolio and Instagram account, then copy the whole
   address of the page you land on (it contains `code=` and `state=`) into
   *After signing in: paste the address you landed on* → **Finish
   connecting** (within 10 minutes). Chopify checks the single-use `state`,
   exchanges the code at `graph.facebook.com/v27.0/oauth/access_token`, and
   reads `/me?fields=client_business_id` and
   `/me/assigned_instagram_accounts?fields=id,username`. If several accounts
   were shared, choose one in Settings.
6. **Alternative without a redirect**: *API setup with Unified login* →
   *Generate access tokens* → add your account as an **Instagram Tester**,
   *Generate token* (shown once) → paste it under *Or paste a token*.
   Chopify verifies it with the same account lookup.

Why a pasted address: Meta requires an HTTPS redirect URL, and Studio only
answers on `http://127.0.0.1`. Chopify does not open ports, run a tunnel or
host a public page; the code in that address is single-use, useless without
your App secret (which stays in Chopify), and Chopify accepts it only with
the `state` it issued in the last 10 minutes.

Access: saving the configuration gives Standard Access, which covers people
with a role on your app (your own account as Instagram Tester). Other
people's accounts need Advanced Access through App Review and the app in
Live mode. Chopify cannot renew a Unified Login token (that needs the
`business_management` permission); if it expires or you remove the app,
Chopify shows *Not connected* and you connect again.

### Instagram Login (older Meta apps)

1. Professional account as above.
2. Meta app → **Instagram** product → *API setup with Instagram business
   login*. Note the **Instagram App ID** and **Instagram App Secret**.
3. Under *Business login settings*, add the OAuth redirect URI
   `http://127.0.0.1:8765/oauth/instagram/callback` (shown in Settings). If
   Meta refuses it, use the token in step 5.
4. **Roles**: add your account as an *Instagram tester* and accept the
   invitation in Instagram (Settings → Apps and websites).
5. In Chopify: Login method *Instagram Login* → App ID and App secret →
   **Save** → **Connect** (or *Or paste a token*: *Generate token* in the App
   Dashboard). Permissions requested: `instagram_business_basic`,
   `instagram_business_content_publish`.
6. **Media hosting** (required for this setup): see below.

Tokens last 60 days; Chopify refreshes them when they are older than 24 hours
and have less than 20 days left. After **Disconnect**, also remove the app in
Instagram (Settings → Apps and websites).

### Both setups

Instagram allows a limited number of API-published posts per account per 24
hours (Meta's pages state 100 and 50 in different places); Chopify checks
`content_publishing_limit` before publishing and waits when it is reached,
and `media_publish` enforces the limit itself. Reels: MP4/MOV, H.264/HEVC,
3 s to 15 min, up to 300 MB. A clip is published once per account; a lost
publish answer is resolved by asking the container before anything is sent
again.

### Media hosting (S3-compatible, Instagram Login only)

Instagram downloads the video from a public HTTPS link. Chopify does not open
ports or tunnels. It uploads only the clip being published to a bucket you
own, under a random name in the prefix you set, and gives Instagram a
presigned link (AWS Signature V4) valid for the hours you set (default 6).
The copy is deleted after Instagram has processed it (published, failed or
expired), and anything left is deleted after 24 hours. Settings shows these
fields only while Instagram uses Instagram Login (or hosting is already
saved, so you can remove it).

Any S3-compatible service works, for example:

* **Cloudflare R2**: create a bucket → *Manage R2 API tokens* → token with
  *Object Read & Write* for that bucket. Endpoint
  `https://<account-id>.r2.cloudflarestorage.com`, region `auto`.
* **AWS S3**: create a bucket (keep "Block all public access" on - presigned
  links still work) and an IAM user with `s3:PutObject`, `s3:GetObject`,
  `s3:DeleteObject` on `arn:aws:s3:::<bucket>/chopify-temp/*`. Endpoint
  `https://s3.<region>.amazonaws.com`, region e.g. `eu-central-1`.
* **Backblaze B2**: application key limited to the bucket; endpoint
  `https://s3.<region>.backblazeb2.com`.

Enter endpoint, bucket, region, access key ID, secret key, prefix and link
lifetime in Settings → Media hosting. Use a bucket only for this purpose and
a key limited to it.

## TikTok

1. <https://developers.tiktok.com> → Manage apps → Create an app.
2. Add **Login Kit** (platform: *Desktop*) and **Content Posting API**.
3. Redirect URI: `http://127.0.0.1:8765/oauth/tiktok/callback` (shown in
   Chopify). Desktop redirect URIs must use `localhost` or `127.0.0.1` with a
   port; `http` is allowed. Chopify sends the PKCE challenge as the hex
   SHA-256 of the verifier, as Login Kit for Desktop requires.
4. Scopes: `user.info.basic` and `video.upload` (draft upload). Request
   `video.publish` only if your product is eligible for Direct Post (below).
5. Submit the app for review as TikTok requires (app description, website,
   privacy policy, terms of service, demo video). Until the Content Posting
   API is approved, Chopify shows *Pending platform approval*.
6. In Chopify: Settings → Publishing accounts → TikTok → client key and
   secret → **Save** → **Connect**.

**Draft upload** sends the video to your TikTok inbox; you finish editing and
post it in the TikTok app. Chopify shows three distinct states: *Draft
uploaded to TikTok* (upload finished, TikTok processing it), *Awaiting the
creator to complete publishing inside TikTok* (TikTok's SEND_TO_USER_INBOX)
and *Published* only when TikTok reports PUBLISH_COMPLETE.

Approval for `video.upload`: in your app add the **Content Posting API**
product (with Login Kit), request the `video.upload` scope, and submit the
app for TikTok's review. Until TikTok approves it, the sign-in does not grant
`video.upload` and Chopify shows *Pending platform approval*. Direct Post
(`video.publish`) is a separate audit.

**Direct Post** is implemented but off. TikTok's guidelines: API clients
must serve a wide audience; *"a utility tool for uploading content to
accounts that you or your team manage"* is not acceptable, and unaudited
clients can only post privately (SELF_ONLY) for at most 5 users per 24 hours.
Chopify used for your own channels does not qualify. Only if your app is a
public product that passed TikTok's audit, tick *My TikTok app passed
TikTok's audit for Direct Post* and connect again (adds `video.publish`).
Direct posts then follow TikTok's UX rules: privacy chosen from the
creator's options with no default, comment/duet/stitch toggles,
commercial-content disclosure and the Music Usage Confirmation.

## X

1. <https://console.x.com> (X Developer Console) → create a project and an app.
2. *User authentication settings* → OAuth 2.0 → type *Web App* (confidential,
   with a client secret) or *Native App* (public, no secret) → callback URL
   `http://127.0.0.1:8765/oauth/x/callback` (shown in Chopify). X's docs:
   "For local development, use `http://127.0.0.1` (not `localhost`)" and
   URLs "must match exactly". The docs do not say whether a port such as
   `:8765` is accepted: register exactly what Settings shows and test the
   sign-in. If the console refuses it, X's docs describe no other loopback
   form, and Chopify has no HTTPS callback for X.
   App permissions: Read and write.
3. Note the **OAuth 2.0 Client ID** (and Client Secret for a confidential
   client).
4. Buy API credits if you want to post (pay-per-use; Chopify never buys
   credits). Creating a post costs **$0.015**; the pricing page lists no
   separate price for media upload. Check
   <https://docs.x.com/x-api/getting-started/pricing> for current prices.
5. In Chopify: Settings → Publishing accounts → X → client ID (and secret) →
   tick *I understand X charges my developer account for each post* →
   **Save** → **Connect**. Scopes: `tweet.read tweet.write users.read
   media.write offline.access`.

Chopify posts only when you press Publish and confirm. If X's answer to a
post request is lost, the job shows *Needs attention* and is never retried
automatically (it could post and be charged twice); retry after checking
your profile.

## YouTube

Unchanged: Settings → YouTube account (Google OAuth client file → Connect
channel). Publishing creates or reuses the clip's upload entry and approves it
with your confirmation; the existing queue uploads it with its quota and
daily-limit safeguards. docs/YOUTUBE.md has the setup and what each upload
status means; Retry on a YouTube job continues that same upload.

## Statuses

Connections: Not connected · Needs configuration · Pending platform approval ·
Not eligible for this use · Connected.
Jobs: Ready to publish · Uploading · Processing · Published · Failed · Rate
limited · Draft uploaded to TikTok · Awaiting the creator to complete
publishing inside TikTok · Needs attention · Publication status unknown ·
Cancelled.

Rules: a clip is published once per platform and account (a second request
returns the existing job); retries happen automatically only when nothing was
created (rate limits, network errors before the post); a job resumes from its
last confirmed step after a restart (saved container, media and publish IDs).
Once a publish request has been sent, a job never becomes *Failed* on its own:
an error, a crash or running out of retries makes it *Publication status
unknown*, and the same clip cannot be queued again for that account until it
is resolved (see *Duplicate protection* above).
