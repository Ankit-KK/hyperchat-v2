# OBS audio playback (Phase 10)

Replaces the legacy `get-current-audio` Media Source polling with a token-authenticated claim endpoint, a small
browser-source audio player driven by realtime events, OBS-token management, replay and the `!vaani`
celebration. Code: `backend/app/obs/`, `backend/app/routers/obs.py`; migration `0013`.

```
approval / payment ──(tx)── donation_audio job ── worker ── audio URL + audio-ready ──► Pusher private-{slug}-audio
OBS browser source  …/obs/player#token=obs_…   (the token stays in the #fragment: never sent, never logged)
  GET  /api/v1/obs/session                     creator, Pusher config, poll interval
  Pusher private-{slug}-audio  (auth: /api/v1/realtime/pusher/auth with x-obs-token)
  POST /api/v1/obs/audio/claim                 on connect, audio-ready, item end/error, Retry-After, every 30 s idle
        tx: SKIP LOCKED pop + audio_played_at + outbox audio-now-playing  → 200 item | 204 (Retry-After)
  one reused <audio> element plays the item
Alerts overlay (frontend, Phase 13) ◄── audio-now-playing / vaani-celebration on private-{slug}-alerts
  GET  /api/v1/obs/alerts/current              the alert it may have missed while connecting (obs-alert-recovery.md)
  POST /api/v1/obs/donations/{id}/picture      the donor picture of the alert playing now: one signed URL, 120 s
OBS Media Source (compatibility):  GET /api/v1/obs/audio/next?token=obs_…  → 302 to the audio file | 204
```

## Decisions (approved P10-D1..D15)

| # | Decision |
|---|---|
| D1 | Dashboard token management: create (the OBS URLs), list (never the token), revoke; the owner can see the URLs again (Q-42, below). |
| D2 | Rotation grace (legacy): creating a token revokes the creator's other tokens 60 s later; the validator accepts `revoked_at > now()`. |
| D3 | Default channel scope only (no custom scopes at creation). Migrated legacy tokens keep working (the ETL stored their hashes) but cannot be displayed. |
| D4 | An item counts as played when claimed (legacy). Replay is the recovery. |
| D5 | Only allow-listed objects of this environment's bucket are served (see below); anything else is marked played and skipped. No open redirect. |
| D6 | A hidden message is never shown (`message: null`) and never spoken (generated TTS → the silence object). |
| D7 | 24-hour queue window: an item scheduled more than 24 h ago is never claimed. |
| D8 | Media Source compatibility endpoint kept (302 / 204, exactly as legacy). |
| D9 | The minimal browser-source player ships with the API (`/obs/player`). |
| D10 | nginx logs `/api/v1/obs/` and `/api/v1/realtime/` without the query string (DEV site). |
| D11 | `audio-now-playing` expires after 30 s in the publisher (other events: 10 min). |
| D12 | The visual alert designs stay with the frontend (Phase 13); this phase defines the event contract. |
| D13 | `!vaani` celebration on every payment-completion path, for `HYPERCHAT_VAANI_CREATORS` (default `ankit,captain_vaani`); credited like any approved donation (goal, leaderboard); no audio. |
| D14 | Several OBS clients split the queue (legacy): use one player per creator. |
| D15 | Dashboard replay for paid + approved donations with audio, 30 per hour per creator; Telegram/Discord replay in Phase 11. |

## Media URLs

Stored URLs are identifiers (docs/media-access.md). The claim and `/audio/next` return a signed URL valid 120 s, signed
inside the claim transaction: a URL that cannot be signed for that item is skipped like any unservable item; if signing
itself is unavailable the answer is 503 and nothing is marked played. The silent file is the API's own `/obs/silence.mp3` (never expires). Realtime
events carry no address at all.

## The queue

`POST /api/v1/obs/audio/claim` (and `GET /api/v1/obs/audio/next`), one transaction:

```sql
SELECT id FROM donations                    -- index donations_audio_queue_idx
WHERE streamer_id = <the token's creator> AND audio_played_at IS NULL AND payment_status = 'success'
  AND moderation_status IN ('approved', 'auto_approved')
  AND audio_scheduled_at <= now() AND audio_scheduled_at >= now() - interval '24 hours'
  AND (hypersound_url IS NOT NULL OR voice_message_url IS NOT NULL OR tts_audio_url IS NOT NULL)
  AND NOT <fully reversed>
ORDER BY audio_scheduled_at, id LIMIT 1 FOR UPDATE SKIP LOCKED;
UPDATE donations SET audio_played_at = now() WHERE id = <it> AND NOT <fully reversed> RETURNING …;
+ realtime_outbox 'audio-now-playing' {kind}  (same transaction)
```

- **Reversed donations (REQ-P1, REQ-P2):** a donation whose whole captured amount is reversed (processed refunds or a
  lost dispute; `app.payments.figures.FULLY_REVERSED`) is not claimed, not replayed (409), not announced (`audio-ready`,
  `audio-now-playing` and `vaani-celebration` are skipped as `reversed`) and its picture is not signed. A partly reversed
  one stays eligible, subject to moderation. The claim and the replay judge this in a statement that starts after they
  hold the donation's row lock, which every writer of `donation_reversals` takes first, so a reversal at the same moment
  is either seen or waits. The figure is the applied reversal: nothing is applied for an open dispute, an imported
  donation, a hold that began before anything was applied, or while payment accounting is off.
- **Audio choice (legacy order):** the hypersound, else the voice message, else the TTS file.
- **Servable URLs:** only exactly one of these:
  - `<public base>/hypersounds/<one segment>.mp3`
  - `<public base>/soundboards/<this creator's slug>/<uuid>.mp3` (the creator's own soundboard audio)
  - `<public base>/voice-messages/<this creator's slug>_<ms>_<hex>.webm`
  - `<public base>/tts-audio/<this creator's id>/<this donation's id>-<tag>.mp3` (or without `-<tag>`: audio generated before it)
  - `<public base>/system/silence.mp3`
- **Anything else is skipped:** other hosts (legacy R2, Supabase storage), other creators' objects, query strings,
  fragments, `..` and encoded separators. Up to 10 such items are skipped per claim.
- **Slug immutability (migration 0086, E8):** ownership of soundboard and voice objects is checked against the
  creator's slug, so the slug never changes: a trigger refuses any change of `streamer_slug` on `streamers` and on every
  slug-keyed table (soundboard slots, swap log, terms acceptances, API keys), for every role. No owner decision provides
  a change path; one would need its own decision and migration.
- **Answer:**
  - `200 {donation_id, kind: hypersound|voice|tts|silence, audio_url, display}`. `display` is the `audio-now-playing` donation object; the signed `audio_url` is the answer's only address.
  - `204` with `Retry-After` when the next item is due within 60 s (for example, the 10 s auto-approve delay).
- **Replay:** `POST /api/v1/dashboard/streamers/{streamer}/donations/{id}/replay`
  (paid, approved, not fully reversed, with audio). It sets `audio_played_at = NULL` and
  `audio_scheduled_at = now()`, writes a `moderation_actions` row (`replay`, `dashboard`), and writes `donation-updated {action: replay}` and `audio-ready`, all in one transaction.

## Realtime events (added to the Phase 9 contract)

| Event | Channel | Written | Payload |
|---|---|---|---|
| `audio-now-playing` | `private-{slug}-alerts` | in the claim transaction | `{event_id, v, donation: {id, name, amount, currency, message (null when hidden), kind, has_media, media_url (`"stored"` or null), media_type, ai_kind, created_at}}` |
| `vaani-celebration` | `private-{slug}-alerts` | in the payment-completion transaction | `{event_id, v, donation_id, name, amount, currency, created_at}` |
| `audio-ready` | `private-{slug}-audio` | audio job completion (Phase 9) and replay | `{event_id, v, donation_id}` |

`audio-now-playing` is expired after 30 s (a late "now playing" is worse than none). It says
what plays (`kind`) and whether a donor picture is stored (`has_media`, always a boolean), never where a file is stored:
the player gets its audio from the claim, the overlay its picture from the picture route. `has_media` does not promise a
picture: that route answers 404 for one that is not this creator's own upload.
`media_url` is a transition marker, never an address: the word `"stored"` when `has_media` is true, else null. An OBS
source keeps the overlay page it loaded, and the page from before `has_media` asks for the picture only when `media_url`
is a string. A later change removes the field, once such sources have been reloaded.

## Overlay contract (for the frontend)

- **Alerts overlay:**
  - shows an alert on `audio-now-playing` and drops duplicates by `event_id` and `donation.id`
  - legacy durations by type: hypersound 10 s, voice/TTS 15 s, text 10 s (HyperEmotes are discontinued (owner decision D16, 2026-11-13))
  - shows no message when it is null
  - shows the AI sound effect / AI music label from `donation.ai_kind` (`sfx` / `music`, migration 0047); the donor's
    prompt is never in an overlay payload
  - plays the celebration on `vaani-celebration`
  - after each (re)subscription, reads `GET /api/v1/obs/alerts/current` and shows an alert it missed in the last
    30 seconds, once (`docs/obs-alert-recovery.md`)
- **Settings, leaderboard and goal:** as in Phase 9 (`settings-updated`, `leaderboard-updated`, public `goal-progress`), with initial
  state from the OBS-token endpoints `GET /api/v1/obs/overlay-config` and `GET /api/v1/obs/leaderboard` (the token's
  creator) and, for the goal, the public `GET /api/v1/public/streamers/{slug}/goal`.

## OBS tokens

`/api/v1/dashboard/streamers/{streamer}/obs-tokens`: owner, linked account or admin; changes need Origin + CSRF.

- **`POST`:**
  - mints `obs_` + 64 hex characters and stores only the SHA-256
  - schedules the creator's other tokens for revocation in 60 s
  - returns the token once, inside `player_url` (`…/obs/player#token=…`) and `media_source_url` (`…/api/v1/obs/audio/next?token=…`)
  - limited to 10 per hour per creator
  - refused with 409 (nothing made, nothing replaced) when the creator's owner changed after the request's access check:
    the check is repeated in the transaction that makes the link, under the creator's row lock
- **`GET`:** id, state (`active | revoking | revoked | expired | inactive`), times, usage count.
- **`DELETE /{id}`:** revokes immediately.

### Showing a link again (Q-42, migration 0121; off by default)
`POST …/obs-tokens/{token_id}/reveal` answers the same two URLs. It replaces nothing.
- **Who:** the creator's present owner only (`streamers.user_id`), with a session that signed in within the last 15
  minutes. Never a linked account, a moderator or an administrator. Copying without showing counts as showing.
- **Limits:** 10 per hour per creator, 30 per day per account. Every showing is a row in `obs_link_reveals`
  (append-only) and an `obs_link_revealed` event (ids only).
- **Refusals:** `obs_link_owner_only` and `sign_in_again` (403), `obs_token_not_found` (404), `obs_link_not_stored`
  (409: made before the feature), `obs_link_ended` (410: replaced, revoked or expired, also
  during the 60 seconds), `obs_link_reveal_unavailable` (503: no key, or the value does not open),
  `obs_link_restore_unverified` (503: a restored database before `python -m app.backup.obs_links` verified it).
- **Stored:** AES-256-GCM, bound to the link, its creator and the key id; only while the link is usable. The database
  clears it when the link ends or `streamers.user_id` changes. Checking a link still uses `token_hash` only.
- **After an owner change** every link of the creator has ended, in the change's own transaction (Q-126 R2): the new
  owner makes new links. This replaces D13's "OBS tokens are kept on a transfer".
- **After a restore** no link is shown until the restore step has ended every restored link and recorded the database
  as verified (`obs_link_restore_checks`, Q-126 R3).
- **Switching it on [APPROVAL]:** the API unit gets the systemd credential `obs-link-keys`: one `<id>:<base64 of 32
  random bytes>` per line, the highest id seals, root-only file, never in `api.env`, the database or a backup. Without it
  links are made and work, and cannot be shown. A lost key only stops showing. To replace a key add a line with a higher
  id and keep the old line until no row names it (`obs_tokens.token_key_id`).
- **After a restore** every link is ended (`docs/backup-recovery.md`, "OBS links"); a link made in another database is
  refused by the API itself.

**Donor picture** (`POST /api/v1/obs/donations/{donation_id}/picture`, `x-obs-token`): `{media_url, expires_in: 120}`,
`no-store`. The alerts overlay asks for it when `audio-now-playing` names a donation with `has_media: true`.
Only the token's own creator, only that creator's paid and approved donation whose audio was claimed in the last
5 minutes (`audio_played_at`), and only the creator's own upload (`payments/rules.upload_key` "media", as the claim).
Every other case is the same `404 {"error": "Picture not found"}`; `503` ("Media playback is not available") without signing (the reason codes are internal: error bodies carry the message only). The URL is never
logged or stored.

**OBS requests** (session, claim, next, channel auth, picture) accept the token in the `x-obs-token` header, or in `?token=` (Media Source).
The `Origin` must be absent, allow-listed, or the API's own origin (the player is served by the API).

- **Limits:**
  - claim / next: 120 per minute per token
  - session: 30 per minute per token
  - donor picture: 30 per minute per token
  - replay: 30 per hour per creator, and one per donation every 10 seconds (REQ-P3): a repeated or simultaneous request
    gets 409 and changes nothing; it still counts towards the API's 30 requests

## Invalid tokens (SR-C1-2, gate P-12)
`app/obs/gate.py`, before any connection is taken, for `/api/v1/obs/*` and for `/api/v1/realtime/pusher/auth` with a token.
Always on; there is no setting.

- Each API process keeps the SHA-256 of every usable link in memory, never a token: about 12 MB at the limit of 100,000.
  With more links than that, unknown tokens go to the database again and an error is logged.
- **The list only refuses. PostgreSQL still checks every request that passes,** so a revoked link stops at once.
- An unknown token waits for one query that all such requests share: at most one a second per process. It therefore
  finds a link made a moment ago.

| Answer | When | The player |
|---|---|---|
| 401 | no token, not 16 to 200 letters, digits, `_` or `-` (what the player accepts), or not found by a query that began after the request came | stops for good |
| 429, `Retry-After: 5` | 20 wrong tokens from this address (then one every 10 s; IPv6 per /64), or 1,000 requests already waiting | tries again |
| 429 | more than 10 requests a second (300 at once) with one usable link, whatever the address | tries again |
| 503, `Retry-After: 5` | the links could not be read within 5 s | tries again |

- A usable link never counts as a failure and is never refused because of its address or of other links. Only a link this process does not
  know yet can get a 429 during an attack; its next try passes.
- These limits count per API process. Two processes together: 600 at once and 20 a second for one link, 40 wrong tokens
  per address (`docs/operations/request-limits.md`, "OBS links and wrong OBS tokens"). The limits per link in PostgreSQL
  are shared by all processes and decide first for a normal source.
- **A usable link never gets a 401 from the gate.** The 429s it can get, and when it recovers by itself:

  | When | How long |
  |---|---|
  | more requests than its limits in PostgreSQL allow (as before) | the next minute; the player claims again after 30 s |
  | a link this process does not know yet, behind an address that used up its wrong tokens | the list is read within about 2 s, so the next try passes |
  | more than 1,000 requests waiting at once, at most for a moment after a restart | the same |

  The next try: the player and the overlays read their session again after 30 s. An overlay's channel sign-in is tried
  again after 5, 10, 30, then every 60 s. The player does not repeat a refused sign-in until Pusher's connection drops;
  until then it claims every 30 s, so alerts play up to 30 s late. An overlay's settings are read again at its next
  subscription; a refused picture leaves that alert with its text.
- Refusals are the security event `obs_request_refused` with the reason, limited as in `app/security/refusals.py`, and
  write no access line. The other refusals of these routes (`request_rejected`) are limited too.
- Tests: `backend/tests/security/test_obs_gate.py`, `test_obs_gate_limits.py`, `test_obs_gate_db.py`. nginx has no limit for these paths yet.

## Player

`/obs/player` is static HTML with `/obs/player.js` and `/obs/player.css`. It has no third-party code, a strict CSP
(`script-src 'self'`, `connect-src 'self' wss://*.pusher.com`, `media-src 'self' <S3 endpoint>/`), and is `noindex`.

1. It reads the token from the fragment. In a normal browser it removes it from the address bar at once. Inside OBS
   (`window.obsstudio`, set by obs-browser when the page's script context is created) the fragment stays: OBS's
   "Refresh cache of current page" and "Refresh browser when scene becomes active" reload the current URL, OBS has no
   address bar, and a fragment is never sent to a server.
2. It loads the session.
3. It checks that audio can play (OBS allows autoplay; a normal browser tab shows one "Click to enable audio" button first).
4. It subscribes to its token's audio channel (`realtime.audio_channel` from the session: `private-{slug}-audio-t{tag}`, per token since NV-4, see `docs/realtime.md`), then claims items one at a time (single-flight, never while playing) on:
   - connecting
   - `audio-ready`
   - an item ending or failing
   - `Retry-After`
   - every 30 s while idle

One reused `<audio>` element plays every item, with no decoding into memory. Without realtime the 30 s claim alone
keeps it working.

Compared with legacy:
- **Idle traffic:** legacy had OBS reload a Media Source every few seconds per creator (an HTTP request, an edge
  function and an RPC each time, plus scene-switcher setup). Now there is one indexed claim every 30 s, plus pushes.
- **Downloads:** each item is fetched once, and replays are usually served from the browser cache (objects are immutable).

## Failure and recovery

| Situation | Behaviour |
|---|---|
| Worker crash | Job and outbox leases are reclaimed. A claimed item is already played; replay brings it back. |
| API restart | Claims are atomic; the player retries. |
| OBS restart | The player claims on load and continues with the next item. |
| Pusher outage or missed `audio-ready` | The 30 s idle claim keeps audio playing. `audio-now-playing` expires after 30 s. |
| R2 failure or missing object | The `<audio>` error moves on after 3 s; the item counts as played. |
| Concurrent claims or OBS clients | `SKIP LOCKED` gives distinct items; never the same item twice. |
| Stale entries | Not claimed after 24 h. |

Moderator notifications at play time (legacy `notify-new-donations`) belong to Phase 11.
