# Public read API (Phase 4)

Unauthenticated `GET` endpoints for the donation page, the tokenless legacy goal overlay and the landing page.
No cookies are required or set; CSRF does not apply (read-only). CORS follows the configured browser-origin
allowlist; requests without an `Origin` header (OBS browser sources) work.

## Who may read what (exposure review, 2026-10-15)

| Tier | Credential | Data |
|---|---|---|
| **Anonymous donor data** | none | E1 profile (donor-page fields), E2 pricing, E4 soundboard, E6 goal (also the tokenless legacy goal overlay), hypersounds, E9 contact config, E7/E8 platform metrics, E11 agency count; the donor actions (upload grant and uploads, checkout, signup) |
| **OBS-token data** | `x-obs-token` (or `?token=`), the creator taken from the token | `GET /api/v1/obs/overlay-config` (overlay display settings), `GET /api/v1/obs/leaderboard` (top donor), `GET /api/v1/obs/alerts/current` (a just missed alert), `GET /api/v1/obs/session`, the audio claim, the private overlay channels |
| **Session-protected dashboard data** | dashboard session (owner, linked account or admin) | every creator setting (`GET /api/v1/dashboard/streamers/{streamer}/settings`), donations, moderation, OBS token management |

CORS and rate limiting restrict browsers and volume; they are not authentication. Overlay settings
(`alert_box_scale`, overlay template ids, `overlay_adjust_mode`, `leaderboard_widget_enabled`,
`leaderboard_bg_enabled`), `goal_activated_at` and donor leaderboard data are never anonymous.

| # | Endpoint | Cache-Control | Response fields |
|---|---|---|---|
| E1 | `GET /api/v1/public/streamers/{slug}` | 60 s | `slug, name, brand_color, brand_logo_url, background_url, tts_enabled, media_upload_enabled, media_max_file_size_mb, soundboard_enabled, hypersound_enabled, ai_sfx_enabled, ai_music_enabled` (the last three: the HyperSound option's choices as the creator switched them, migration 0047) |
| E2 | `GET …/{slug}/pricing?currency=INR` | 60 s | `currency, min_text, min_tts, min_voice, min_hypersound, min_media, min_ai_sfx, min_ai_music, ai_sfx_seconds, ai_music_seconds, tts_enabled, message_char_tiers[{min_amount, max_chars}] \| null, voice_duration_tiers[{min_amount, max_duration_seconds}]`. `min_text`, `min_voice`, `min_media`, `message_char_tiers` and `voice_duration_tiers` follow what the creator set in the dashboard (PAY-14, `docs/dashboard-api.md` G1), never below their floors (`docs/dashboard-api.md` G1); unset values keep the earlier defaults |
| E3 | ~~`GET …/{slug}/overlay-config`~~ | – | **removed (2026-10-15)**: OBS-token data, `GET /api/v1/obs/overlay-config` (the token's creator) |
| E4 | `GET …/{slug}/soundboard` | 60 s | `sounds[{id, sound_id, buyable, display_name, audio_url, thumb_url}]`. `sound_id` names the sound for checkout and preview (`media-access.md`), `null` when there is none; `audio_url` is always the word `"stored"`; `buyable`: this creator offered the sound when the list was made, which can be up to about two minutes ago (the library list and this answer are each kept 60 s). It is no promise: checkout decides again, and also whether the creator can take donations. The board may wait up to 2 seconds for the storage; if the sound library cannot be read by then, it answers with every `buyable` false and `no-store`, and for the next 5 seconds it does so at once |
| E5 | ~~`GET …/{slug}/leaderboard`~~ | – | **removed (2026-10-15)**: OBS-token data, `GET /api/v1/obs/leaderboard` (the token's creator) |
| E6 | `GET …/{slug}/goal` | 10 s | `active, name, target_amount_inr, progress_inr, brand_color, goal_overlay_id`; every field except `active` is `null` while no goal is active (no stale goal) |
| E7 | `GET /api/v1/metrics/platform` | 300 s (+ in-process cache) | `total_interactions, total_alerts, active_streams`, of the creators marked real (agency-program.md) |
| E8 | `GET /api/v1/metrics/showcase` | 60 s (+ in-process cache) | `streamers_live, alerts_last_24h, last_sync`, of the creators marked real (agency-program.md) |
| E9 | `GET /api/v1/public/config` (D5) | 300 s | `contact {name, email, phones[], discord_url}` |
| E10 | `GET /api/v1/public/streamers?limit=50&cursor=&q=` (G5) | 60 s | `creators[{slug, name, brand_logo_url, background_url, brand_color}], next_cursor, has_more`: **active** creators only (see [Creator list](#creator-list-e10-review-gap-g5)) |
| E11 | `GET /api/v1/metrics/agencies` | 300 s (+ in-process cache) | `active_agencies`: the number of approved agencies whose status is `active` and that an administrator marked real (agency-program.md; test and unclassified agencies are not counted). Pending, rejected, suspended and closed ones are not counted; no name or other detail is public |

Errors: `404 {"error": "Streamer not found"}` for unknown, malformed, `pending` and `rejected` slugs
(identical, so the endpoints cannot tell a hidden creator from an unknown slug; active creators are listed by E10); `404 {"error": "Soundboard not
enabled"}` (the Custom Soundboard is served only while the creator is eligible **and** its owner accepted the
current terms, D3; the profile's `soundboard_enabled` means exactly that); `400 {"error": "Unsupported currency"}`; `429 {"error": "Too many requests"}` from Nginx.

Rate limiting: Nginx, per client IP, 10 requests/s with bursts of 20 on `/api/v1/public/` and
`/api/v1/metrics/` (`deploy/nginx/snippets/`); verified by `tests/e2e/nginx_ratelimit_check.sh`.
The database `rate_limits` table is not used for these reads.

Never returned: emails, user/creator ids, password or session data, CSRF/OBS tokens, API keys,
order/provider ids, donation messages, individual donation amounts, payment configuration,
moderation/TTS internals, `custom_page_path`, `pusher_group`, Discord/Telegram ids, overlay display settings,
`goal_activated_at`, donor names or totals (the leaderboard is OBS-token data). The only donor-derived figure is
the goal's aggregate progress (E6).
`sounds[].id` is the opaque soundboard slot id (needed later to choose a sound when donating).

## Creator pages are provisioned automatically (CRE-9)
There is no per-creator code or route.

**Backend (in place):**
- **Lookup:** every public route resolves `{slug}` from the database on each request and serves only `active` creators (`app/public/repository.py`).
- **Hidden states:** unknown, pending, rejected, suspended and malformed slugs all get the same uncached 404.
- **Activation:** `POST /api/v1/admin/creators/{id}/activate` makes the page appear on its next request; successful responses are cached for at most 60 s.
- **Suspension:** hides the page the same way.
- **Donations:** gated separately at checkout (eligibility, payment readiness, KYC enforcement).
- **Slugs:**
  - new slugs refuse the site's own top-level paths and the marketing site's paths (`RESERVED_SLUGS` in `app/admin/service.py`; see [Creator list](#creator-list-e10-review-gap-g5));
  - slugs cannot be changed afterwards.

**Frontend (phase 13):** one dynamic `/:slug` route that calls `GET /api/v1/public/streamers/{slug}`, with no creator-specific pages or bundled per-creator assets. Its top-level routes must be kept within `RESERVED_SLUGS`.

## Creator list (E10, review gap G5)

`GET /api/v1/public/streamers` feeds the marketing site's live creator list (owner decision R7, 2026-11-26) and later
the apex sitemap. It is anonymous and sets no cookie, like E1.

- **Who:** only `active` creators. It uses the same rule as E1 (`VISIBLE` in `app/public/repository.py`). Pending,
  rejected and suspended creators never appear.
- **Fields:** exactly `slug, name, brand_logo_url, background_url, brand_color` (the creator-card fields; extra fields
  are forbidden by the response model). Nothing else from E1 is listed.
- **Order and paging:** ordered by slug (database collation). The cursor is opaque: pass `next_cursor` back as
  `cursor` while `has_more` is true. `limit` is 1-200, default 50; outside that range is 422, and a malformed cursor
  is `400 {"error": "Invalid cursor"}`. Keyset paging stays complete and duplicate-free while creators are added.
- **Search:** optional `q` (at most 64 characters) is a case-insensitive literal prefix of the slug or the name
  (`_` and `%` are not wildcards).
- **Cache:** `Cache-Control: public, max-age=60` on success, so a newly activated or suspended creator shows up or
  disappears within 60 s; errors are not cached. Rate limits are the Nginx `/api/v1/public/` limits above.

**Reserved marketing paths (owner decision R6).** The Next.js app owns the `hyperchat.space` apex and forwards the
marketing site's paths to it (PDP v2.0 addendum §2.1), so these are reserved and no creator can take them:
`features`, `creators`, `company`, `whats-new`, `demo-signup`, `viewer-terms`, `shipping`, `partner-program`
(added 2026-12-06), `legal-archive`, the
static folders `images`, `intro`, `licenses`, `mascot`, `partners`, `sculpture`, `social`, and `robots`. `support`,
`privacy-policy`, `terms-and-conditions`, `cancellation-refunds`, `feature-showcase`, `about`, `contact`, `assets`
and `sitemap` were already reserved. Any new marketing route needs its name reserved first. Existing creators holding
one of these slugs are found with the read-only `deploy/tools/reserved_slug_clashes.py` (`HYPERCHAT_READONLY_DSN`;
prints slug and id prefix only; exit 0 = none, 1 = clashes, 2 = no DSN or read failed), run by the owner on DEV and
production.

## Intentional differences from the legacy Edge Functions (decisions D1-D10)
| Topic | Legacy | v2 |
|---|---|---|
| Hypersound library (`list-hypersounds`) | live R2 listing | not in Phase 4; moves to Phase 6 with R2 (D1) |
| Top donor | always public | OBS token only (`GET /api/v1/obs/leaderboard`, owner decision 2026-10-15: the donor page does not show it); `null` while the widget is off or totals are zero; ties broken by name (D2) |
| Latest-donations feed | with OBS token | not in Phase 4 (Phase 10, OBS endpoints) (D2) |
| Inactive creators | pricing/config/goal served for any existing slug | `pending`/`rejected` give the same 404 as unknown slugs (D3) |
| Currency | unknown currency priced as INR | only the 8 legacy currencies; others 400 (D4) |
| Goal progress | re-converted each donation with the fixed rate table | sums the stored `donations.amount_inr` (D4), net of applied refunds / lost disputes (PAY-15 stage 4: Σ `net_inr` of `app/payments/figures.py`; paid and approved donations since the goal was activated) |
| Field names | camelCase (`minText`, `topDonator`, `currentProgress`) | snake_case (D5) |
| Overlay config | included the creator `id` | no ids (privacy) |
| Request format | `POST` with JSON body (`streamer_slug`) | `GET` with the slug in the path |
| Showcase metrics | counted `payment_status = 'completed'` (never true → always 0); `streamersLive` = all creators | successful, approved donations in the last 24 h; `streamers_live` = active creators (D7) |
| Profile images / tagline | static frontend assets + hard-coded tagline per page | `brand_logo_url` / `background_url` from the database; no tagline (D8) |
| `custom_page_path` | used by hand-written pages | never exposed (D9) |
| Reviews, signups, Discord link | public table reads / browser inserts / config function | not part of Phase 4 (D10); signups added in backend completion G3, the Discord link in D5 (below) |

## Public contact config (owner decision D5, 2026-10-15)

`GET /api/v1/public/config` (E9) gives the frontend the platform's static contact details and Discord invite:

```json
{"contact": {"name": "…", "email": "…", "phones": ["…"], "discord_url": "https://discord.gg/…"}}
```

The values come only from `HYPERCHAT_PUBLIC_CONTACT_NAME`, `HYPERCHAT_PUBLIC_CONTACT_EMAIL`,
`HYPERCHAT_PUBLIC_CONTACT_PHONES` (comma-separated) and `HYPERCHAT_PUBLIC_DISCORD_URL`; an unset value is
`null` (`phones`: `[]`). They are intentionally public and validated at startup (a malformed value stops the API
from starting): the name is trimmed, at most 80 characters, without control characters; the email is trimmed and
lowercased; each phone (at most 5) has 6–15 digits and only spaces, a leading `+`, parentheses and hyphens; the
Discord URL is `https://discord.gg/<code>` or `https://discord.com/invite/<code>` without query, fragment,
credentials or port. No database, no session; the response models forbid any other field, so no setting can leak.

**There is no contact form.** The legacy `submit-contact` function was broken (its table never existed in the legacy
database) and is retired: there is no contact-submission API, and the frontend shows these details, the Discord invite
and the signup interest form below. V2's `contact_submissions` table (migration 0005) remains, unused.

## Signup interest form (backend completion G3)

Since KYC PR2 (migration 0021) each new signup is a creator **application** (`review_status = 'submitted'`, set by the server; the request cannot set any review field). Admins review it (`/api/v1/admin/applications`); the form itself is unchanged: it never creates an account, and a repeated email gets the identical answer.

`POST /api/v1/public/signups` replaces the legacy signup dialog's direct browser insert into `user_signups`.
No cookies; the request must come from a trusted frontend `Origin` (403 otherwise, checked before the body),
and each IP may submit 5 times per hour (`rate_limits`, bucket `signup:create`; 429 after that).

Body (JSON, no other fields): `name` (1–100), `email` (5–255, legacy pattern), `mobile_number` (8–20: digits,
spaces, `+ - ( )`), optional `youtube_channel` (≤ 500) and `instagram_handle` (≤ 100). Values are trimmed, the
email is lowercased, control characters are refused, and an empty optional field is stored as NULL. Invalid
bodies answer 422.

Response: `201 {"status": "received"}` with `Cache-Control: no-store`, **also for an email that already signed
up** (in any letter case): nothing is stored or overwritten, and the answer does not reveal whether the address
was known (legacy said "This email is already registered"). **Owner decision D14 (2026-10-15): keep this
identical response**, which prevents email / account enumeration; the frontend shows the same generic success
message in both cases ([`backend-completion-checklist.md`](backend-completion-checklist.md)). A database failure answers
`503 {"error": "Signups are unavailable right now. Please try again later."}`. No email is sent; the security
log records rejections and failures by reason and IP, never the submitted values.

## Playing a sound

These responses carry no audio address (docs/media-access.md). Ask for one sound at a time:
anonymous `POST /api/v1/public/streamers/{slug}/sounds/play` (only what checkout would sell), signed-in
`POST /api/v1/dashboard/streamers/{streamer}/soundboard/play`; body `{"sound_id": "…"}` (public) or
`{"slot_id": "…"}` (dashboard, the board's `id`); until release 3b a `{"sound_url": "…"}` from an older page works
too. Exactly one of them. Answer
`{"url": "<signed, 120 s>", "expires_in": 120}`.
