# Publishing to YouTube, Instagram, TikTok and X

Share & Export → choose a clip → choose destinations → adjust each platform's
text and settings → **Publish…** → review every post → **Publish**. Each
destination is a separate job: one failing never undoes another. A platform is
shown as **Published** only when its API confirmed the post (with its ID, and
its URL when the platform gives one). **Export packages** remains as the manual
fallback (files to post yourself); it is never shown as published.

Chopify uses only official APIs. It never stores passwords, automates a
browser, scrapes or uses unofficial endpoints, and it adds no watermark.

## Capability matrix (checked against the official docs, Dec 2026)

| Platform | Official API | Authentication | Video upload | Publish endpoint | Account requirements | App review | Cost |
|---|---|---|---|---|---|---|---|
| YouTube | YouTube Data API v3 | OAuth 2.0 (Desktop app, PKCE, loopback) | Resumable `videos.insert` (existing queue) | same | A YouTube channel | Google verification only for apps used by others; your own unverified app works for your account (7-day refresh tokens in "Testing") | Free; quota 100 uploads/day (default) |
| Instagram | Instagram API with Instagram Login | OAuth (Instagram Business Login) or a token generated in the Meta App Dashboard | Meta fetches the video from a public HTTPS URL (`video_url`) → Chopify's media hosting | `POST /{ig-user-id}/media` (REELS) → status → `POST /{ig-user-id}/media_publish` | Instagram **professional** account (Business or Creator) | Standard Access: accounts with a role on your app. Others: **Advanced Access = App Review + Business Verification** | Free API; you pay for your own storage bucket |
| TikTok | Content Posting API | OAuth 2.0 Login Kit (desktop: PKCE, `127.0.0.1` redirect) | Chunked `FILE_UPLOAD` (5–64 MB chunks) | Draft: `/v2/post/publish/inbox/video/init/`; Direct: `/v2/post/publish/video/init/`; status: `/v2/post/publish/status/fetch/` | Any TikTok account (unaudited apps: private accounts only for Direct Post) | Content Posting API must be approved for your app; **Direct Post public posting requires TikTok's audit**; unaudited: private-only, ≤5 users/24 h | Free API |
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
| Instagram | Implemented; works once configured | A Meta app, a professional account with a role on it (or App Review for others), and media hosting |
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
registered.

## Instagram

1. **Account**: switch your Instagram account to a professional account
   (Business or Creator) in the Instagram app.
2. **Meta app**: <https://developers.facebook.com/apps> → Create app →
   *Business* type → add the **Instagram** product → *API setup with
   Instagram business login*.
3. Note the **Instagram App ID** and **Instagram App Secret** shown there.
4. Under *Business login settings*, add the OAuth redirect URI shown in
   Chopify (Settings → Publishing accounts → Instagram), for example
   `http://127.0.0.1:8765/oauth/instagram/callback`. If Meta does not accept
   it, use step 6 instead.
5. **Roles**: App Roles → add your Instagram account as an *Instagram
   tester* and accept the invitation in Instagram (Settings → Apps and
   websites). Without App Review only accounts with a role can be used.
6. In Chopify: Settings → Publishing accounts → Instagram → enter App ID and
   App Secret → **Save** → **Connect** (or open *Or paste a token*, click
   *Generate token* next to your account in the App Dashboard and paste it).
   Permissions requested: `instagram_business_basic`,
   `instagram_business_content_publish`.
7. **Media hosting** (required): see below.

Tokens last 60 days; Chopify refreshes them when they are older than 24 hours
and have less than 20 days left. Instagram has no token-revocation API for
this login: after **Disconnect**, also remove the app in Instagram (Settings →
Apps and websites). Instagram allows a limited number of API-published posts
per account per 24 hours (the reference pages say 50); Chopify checks
`content_publishing_limit` before publishing and waits when it is reached.
Reels: MP4/MOV, H.264/HEVC, 3 s to 15 min, up to 300 MB.

### Media hosting (S3-compatible)

Instagram downloads the video from a public HTTPS link. Chopify does not open
ports or tunnels. It uploads only the clip being published to a bucket you
own, under a random name in the prefix you set, and gives Instagram a
presigned link (AWS Signature V4) valid for the hours you set (default 6).
The copy is deleted after Instagram has processed it (published, failed or
expired), and anything left is deleted after 24 hours.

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
lifetime in Settings → Publishing accounts → Media hosting. Use a bucket only
for this purpose and a key limited to it.

## TikTok

1. <https://developers.tiktok.com> → Manage apps → Create an app.
2. Add **Login Kit** (platform: *Desktop*) and **Content Posting API**.
3. Redirect URI: the one shown in Chopify, e.g.
   `http://127.0.0.1:8765/oauth/tiktok/callback` (desktop apps may use
   `127.0.0.1` with a port).
4. Scopes: `user.info.basic` and `video.upload` (draft upload). Request
   `video.publish` only if your product is eligible for Direct Post (below).
5. Submit the app for review as TikTok requires (app description, website,
   privacy policy, terms of service, demo video). Until the Content Posting
   API is approved, Chopify shows *Pending platform approval*.
6. In Chopify: Settings → Publishing accounts → TikTok → client key and
   secret → **Save** → **Connect**.

**Draft upload** sends the video to your TikTok inbox; you finish editing and
post it in the TikTok app. Chopify shows *Draft uploaded to TikTok, awaiting
user completion*, and *Published* only when TikTok reports PUBLISH_COMPLETE.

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
   as shown in Chopify, e.g. `http://127.0.0.1:8765/oauth/x/callback`.
   Permissions: Read and write.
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
daily-limit safeguards. docs/YOUTUBE.md has the setup.

## Statuses

Connections: Not connected · Needs configuration · Pending platform approval ·
Not eligible for this use · Connected.
Jobs: Ready to publish · Uploading · Processing · Published · Failed · Rate
limited · Draft uploaded to TikTok, awaiting user completion · Needs
attention · Cancelled.

Rules: a clip is published once per platform and account (a second request
returns the existing job); retries happen automatically only when nothing was
created (rate limits, network errors before the post); a job resumes from its
last confirmed step after a restart (saved container, media and publish IDs).
