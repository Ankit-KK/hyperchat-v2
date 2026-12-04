# Private media and signed URLs

**All media buckets are private** (owner decision 2026-12-05): no r2.dev URL, no public custom domain, no Worker, no
proxy. Every retrieval is a presigned S3 `GET` issued by the backend. No migration; uploads and storage are unchanged.

The database keeps the same URL as before, `<HYPERCHAT_R2_PUBLIC_BASE_URL>/<key>`. It is now an **identifier**: the
setting is a fixed prefix and need not resolve. **Do not change it** on an environment that already has rows.

## Who gets a URL

| What | Where | Permission | Lifetime |
|---|---|---|---|
| Alert audio and donor image | `POST /api/v1/obs/audio/claim`, `GET /obs/audio/next` | OBS token | 120 s |
| One sound, anonymous | `POST /api/v1/public/streamers/{slug}/sounds/play` `{sound_url}` | a sound on that creator's visible board, or a library sound the creator has not hidden while hypersounds are on; trusted Origin (keeps other sites out, authenticates nobody) | 120 s |
| One own sound | `POST /api/v1/dashboard/streamers/{s}/soundboard/play` | owner, linked account or admin (CSRF) | 120 s |
| One donation's media | `POST /api/v1/dashboard/streamers/{s}/donations/{id}/media` | same; that creator's paid donation | 120 s |
| Telegram / Discord buttons | moderation messages | the creator's moderators, as before | 1 h |
| Pictures: logos, backgrounds, sound thumbnails and images | inside the responses that list them (public ones need no registration) | same as the response | 24 h, the same URL reused for 12 h |
| Silent file | `GET /api/v1/obs/session` `silence_url` | OBS token | 24 h |

Audio and donor media stay identifiers in lists; one request gets one item. Anonymous previews are limited per IP
(30/min, 200/day, 30 different sounds/hour) and per creator (600/10 min). A signed URL is a bearer URL: until it expires
it can be reused or shared, and anything that can be viewed or played can be copied. Signed URLs are never logged or
stored. A picture or sound that cannot be signed is left out; there is no unsigned fallback.

Moderators: after an hour a button link stops working. Telegram `/pending` sends fresh ones; a Discord moderator without
a dashboard account cannot reopen the media. A signed URL longer than 512 characters gets no button.

Lifetimes against playable length: voice and AI music at most 30 s, AI effects 10 s, generated speech 60 s. A seek or
Range request after expiry fails.

## Caching

The same picture URL is reused for 12 h per API process (so two processes can hand out two URLs for one picture), and
always has at least 12 h left when served. The creator page re-reads the API without its cache when a cached picture URL
has expired. The share card is rendered by the web app from the signed URL; social sites receive the rendered image, not
an expiring link.

## Configuration (owner; each step needs approval)

Separate DEV and production buckets and credentials. DEV first, end to end. No Cloudflare zone, DNS record or domain is
needed.

1. **Write token** (existing): confirm it is **Object Read & Write on this one bucket**, not an Admin token.
2. **Read token** (new): R2 → Manage API tokens → permission **Object Read only**, apply to **this bucket only**. Set
   `HYPERCHAT_R2_READ_ACCESS_KEY_ID` and `HYPERCHAT_R2_READ_SECRET_ACCESS_KEY`. It must differ from the write token.
3. **Web app**: set `HYPERCHAT_MEDIA_BASE_URL=https://<account id>.r2.cloudflarestorage.com/<bucket>`.
4. **Deploy** the backend and web app. Signed URLs work while the bucket is still public; run the smoke suite.
5. **Close every public path**: in the bucket's settings disable the **Public Development URL** (r2.dev) and remove every
   **custom domain**. No Worker may be bound to the bucket. Platform library files and every other object stay.
6. **Verify** with objects that exist (read only, no credentials):

   ```
   python -B deploy/tools/check_media_access.py \
     --base https://pub-<old>.r2.dev --s3 https://<account id>.r2.cloudflarestorage.com/<bucket> \
     --key system/silence.mp3 --key voice-messages/<name>.webm --key donation-media/<name>.gif \
     --key soundboards/<slug>/<uuid>.mp3 --key tts-audio/<creator>/<name>.mp3 --key hypersounds/<name>.mp3 \
     --key hypersound-thumbs/<name> --key creator-assets/<uuid>/logo/<sha256>.webp
   ```

   Then run the smoke suite with `HYPERCHAT_SMOKE_MEDIA_PROTECTED=1`, and by hand: a signed URL plays and seeks, fails
   after its lifetime, OBS plays an alert, the creator page shows its pictures, a Telegram and a Discord button open.

## Rollback

**Never re-enable r2.dev or add a public domain.** The bucket is closed only after signed access works (step 4), so a
failure afterwards is fixed forward or by redeploying the last release **that signs**. A release older than this one
cannot show protected media and is not a rollback target once the bucket is closed.

## Rows written under another base

References keep working because the base setting does not change. If it ever must,
`HYPERCHAT_R2_PREVIOUS_PUBLIC_BASE_URLS` lists earlier bases of the same bucket; OBS, bot buttons, donation media and
signing honour them, checkout and the worker's voice check do not.

## Not covered yet

* No frontend code plays audio. When it does, add `media-src https://<account id>.r2.cloudflarestorage.com` to
  `apps/web/lib/headers.ts` (and the admin policy if it plays media). The admin app's `img-src 'self' data:` shows no
  remote pictures, as before.
* A future alerts overlay cannot show a donor image from `audio-now-playing` (identifiers only). Decide when it is built.
