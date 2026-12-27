# Private media and signed URLs

**All media buckets are private** (owner decision 2026-12-05): no r2.dev URL, no public custom domain, no Worker, no
proxy. Every retrieval by a browser or player is a presigned S3 `GET` issued by the backend, with **one approved
exception** (owner decision 2026-12-23): the agency's logo, which the API answers itself. Any other exception needs the
owner's approval. No migration; uploads and storage are unchanged.

The database keeps the same URL as before, `<HYPERCHAT_R2_PUBLIC_BASE_URL>/<key>`. It is now an **identifier**: the
setting is a fixed prefix and need not resolve. **Do not change it** on an environment that already has rows.

## Who gets a URL

| What | Where | Permission | Lifetime |
|---|---|---|---|
| Alert audio and donor image | `POST /api/v1/obs/audio/claim`, `GET /obs/audio/next` | OBS token | 120 s |
| The alert overlay's donor picture | `POST /api/v1/obs/donations/{id}/picture` | OBS token; that creator's paid, approved donation claimed for playback in the last 5 minutes, own upload only | 120 s |
| One sound, anonymous | `POST /api/v1/public/streamers/{slug}/sounds/play` `{sound_id}` (or `{sound_url}`) | **exactly what checkout sells** (`soundboard/library.buyable_sounds`, used by both); trusted Origin (keeps other sites out, authenticates nobody) | 120 s |
| One own sound | `POST /api/v1/dashboard/streamers/{s}/soundboard/play` | owner, linked account or admin (CSRF) | 120 s |
| One donation's media | `POST /api/v1/dashboard/streamers/{s}/donations/{id}/media` | same; that creator's paid donation | 120 s |
| Telegram / Discord buttons | moderation messages | the creator's moderators, as before | 1 h |
| Pictures: logos, backgrounds, sound thumbnails and images | inside the responses that list them (public ones need no registration) | same as the response | 24 h, the same URL reused for 12 h |
| An agency's logo | `GET /api/v1/agency/profile/logo`, `GET /api/v1/admin/agencies/{id}/logo` | the agency's owner (own logo only), or an administrator | the approved exception, no URL: the API answers the image, `no-store` |
| Silent file | `GET /obs/silence.mp3` (served by the API; generated, not from R2) | none: 4 KB of silence | never expires |

The creator's donation list, the moderation queue and result and the admin donation list say only that a file exists
(`has_voice`, `has_tts`, `has_hypersound`, `has_media`). The sound lists, the creator's board and the upload answers
name a file by its identifier (below); their old address fields hold only the word `stored`. One request gets one item. Anonymous previews are limited per IP
(30/min, 200/day, 30 different sounds/hour). Each creator also has a shared budget (600/10 min); once it is used up,
each IP still gets 5 previews per 10 min for that creator, so a few busy addresses cannot switch previews off for
everyone (viewers behind one shared address share those 5). A signed URL is a bearer URL: until it expires
it can be reused or shared, and anything that can be viewed or played can be copied. Signed URLs are never logged or
stored. A picture or sound that cannot be signed is left out; there is no unsigned fallback.

Moderators: after an hour a button link stops working. Telegram `/pending` sends fresh ones; a Discord moderator without
a dashboard account cannot reopen the media. A signed URL longer than 512 characters gets no button.

Lifetimes (owner-approved 2026-12-05): pictures 24 h, audio and donor media 120 s, moderator buttons 1 h.

Lifetimes against playable length: voice and AI music at most 30 s, AI effects 10 s, generated speech 60 s. A seek or
Range request after expiry fails.

## Opaque identifiers (SRP-RAW-URLS, release 1)

`app/security/media_ids.py`. An identifier is a **reference, never proof of permission**: the server turns it into a key
and then runs every check it runs for a URL. The donation always stores the server's own `<base>/<key>`.

| Identifier | Made from | Accepted by |
|---|---|---|
| `sound_id` | HMAC of the object key | checkout, anonymous preview: only among the sounds this creator sells now |
| `upload_id` | `<ms>.<32 hex random>.<ext>`; the key's random part is an HMAC of it with the creator and the folder | checkout, for that creator and that kind of file |
| slot `id` | the database id | the creator's own preview, on their own board |

- **Secret:** `HYPERCHAT_UPLOAD_GRANT_SECRET`. Without it `sound_id` is null and identifiers are refused, and
  since release 3a no answer carries a URL to use instead: set it before 3a is deployed.
  Changing it ends the identifiers in open pages (reload), never a donation already made.
- **Encoding:** every hashed field is written with its byte length, so two different inputs never give the same message.
- **Releases:** 1, both forms sent and accepted; 2, the pages send identifiers; 3a (this one), the lists and upload
  answers carry the word `stored` where the URL was, and URLs are still accepted; 3b, URLs are refused as input. 3a and
  3b each need the owner's approval. Going back: the pages first, then the API (an older API refuses the new fields).
- **A page left open since before release 2** can still buy a sound from a list it had already read. A file it uploads
  under 3a comes back without a URL, so its checkout is refused before an order exists; reloading the page helps.
- **Limits that stay:** an `upload_id` is valid for 23 hours, for one creator and one kind of file, and is not tied to a
  single donation (the URL is not either); tying it needs a table and its own approval. A library file must never be
  overwritten with another sound under the same name: its `sound_id` would not change.
- **Later payment attempts** (`PaymentService.next_attempt`) use the file recorded with the donation, never another one.
  They take no identifier and are not part of this change.

## Anonymous previews

A preview is allowed only for a sound checkout would sell for that creator now: the creator can take donations,
HyperSounds are on, and, with a usable Custom Soundboard, the library sound is on the visible board. So creator custom
sounds are **not** anonymously previewable (checkout does not sell them yet), even though the public board lists them.
The creator's own dashboard preview covers every sound on their board.

## Stored URL forms

The signer accepts a stored URL that is exactly `<base>/<key>`, percent-encoded or literal (older rows hold library
names with spaces). A query, fragment, encoded separator or relative segment is refused, and so is any other host. The
base never changes, so there is no alias setting.

Checked read-only on DEV on 2026-12-04 21:38 UTC: the configured base holds only the 6 silence references; every other
media reference is on other hosts, whose objects are not in the DEV bucket.

## Caching, share cards, long streams

The same picture URL is reused for 12 h per API process (so two processes can hand out two URLs for one picture), and
always has at least 12 h left when served. Pages are rendered per request; the creator page re-reads the API without its
cache when a cached picture URL has expired. Audio is signed at each request, never reused, so a long-running OBS source
holds no URL that can lapse: the silent file is static and every alert gets a fresh one at claim time.

The share card is fetched by the web app and passed to the renderer inline, so the signed URL is not logged; social
sites receive the rendered image. **Uploaded creator pictures are WebP, which the renderer (`next/og`) cannot draw**, so
the card shows the creator's initial instead. This predates private media.

## DEV configuration sequence (not executed; each step needs the owner's approval)

Separate DEV and production buckets and credentials. DEV first, end to end. No Cloudflare zone, DNS record or domain.

1. **Write token** (existing): confirm it is **Object Read & Write on `hyperchat-dev-media` only**, not an Admin token.
2. **Read token** (new): R2 → Manage API tokens → permission **Object Read only**, apply to **that bucket only**.
3. **API env** (`/etc/hyperchat/api.env`, API and worker): add `HYPERCHAT_R2_READ_ACCESS_KEY_ID` and
   `HYPERCHAT_R2_READ_SECRET_ACCESS_KEY` (must differ from the write token). Leave every other R2 value, including
   `HYPERCHAT_R2_PUBLIC_BASE_URL`, as it is.
4. **Web app**: set `HYPERCHAT_MEDIA_BASE_URL=https://<account id>.r2.cloudflarestorage.com/hyperchat-dev-media`.
5. **Deploy** backend and web app while the bucket is still public. Without the read token this release answers 503 to
   OBS and shows no pictures, so step 3 comes first. Check the startup log says `r2_signing_configured: true`.
6. **Test** while still public: the smoke suite; a signed URL plays, seeks and is refused after its lifetime; OBS plays an
   alert and a silent alert; the creator page shows pictures; a Telegram and a Discord button open.
7. **Close the public path**: disable the bucket's **Public Development URL** (r2.dev) and remove any custom domain. No
   Worker may be bound to the bucket.
8. **Verify** with objects that exist (read only, no credentials):

   ```
   python -B deploy/tools/check_media_access.py      --base https://pub-<dev>.r2.dev --s3 https://<account id>.r2.cloudflarestorage.com/hyperchat-dev-media      --key system/silence.mp3 --key hypersounds/<name>.mp3 --key hypersound-thumbs/<name>
   ```

   Add one `--key` for every other kind the bucket holds (voice, donor image, soundboard, generated audio, creator
   image). Then the smoke suite with `HYPERCHAT_SMOKE_MEDIA_PROTECTED=1`.

DEV's platform library points at another host, so there is nothing to sell or preview there until library files are in
the DEV bucket and the platform table points at them.

## Rollback

**Never re-enable r2.dev or add a public domain.** The bucket is closed only after signed access works (steps 5 and 6), so a
failure afterwards is fixed forward or by redeploying the last release **that signs**. A release older than this one
cannot show protected media and is not a rollback target once the bucket is closed.

## Not covered yet

* No frontend code plays audio. When it does, add `media-src https://<account id>.r2.cloudflarestorage.com` to
  `apps/web/lib/headers.ts` (and the admin policy if it plays media). The admin app's `img-src 'self' data:` shows no
  remote pictures, as before.
* The alerts overlay shows a donor image by asking `POST /api/v1/obs/donations/{id}/picture` for the donation that
  `audio-now-playing` names: the event says `has_media` and carries no address, and each request signs one item.
