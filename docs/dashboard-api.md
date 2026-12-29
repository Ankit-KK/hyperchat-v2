# Creator dashboard API (Phase 5)

Cookie-authenticated endpoints for the creator dashboard: settings, donations (list, stats, CSV
export), moderation (queue + actions), Telegram/Discord moderators, and the terms-of-service gate.
Code: `backend/app/dashboard/` (models, validation, moderation state machine, CSV encoding,
repository, service) and `backend/app/routers/dashboard.py`.

- **Authentication:** the `__Host-hc_session` cookie (Phase 2). POST/PATCH/DELETE also need an
  allowlisted `Origin` and the session's `x-csrf-token` header.
- **Authorization:** every creator route uses `require_streamer_access` (Phase 3): the owner
  (`streamers.user_id`), a linked account (`users.streamer_id`) or an admin. A creator nobody has
  claimed is admin-only. `pending` and `rejected` creators keep their dashboard. `{streamer}` is the
  creator's UUID or slug. Every account except an admin also needs its records of the current legal documents
  (migration 0091, `docs/legal-acceptance.md`): otherwise `403 {"error", "code": "legal_acceptance_required",
  "outstanding": [...]}`.
- **Scoping:** every query filters by the creator's id, so a donation or moderator id that belongs
  to another creator (or is not a UUID) is a 404 and nothing is changed.
- **Caching:** every response under `/api/v1/dashboard/` and `/api/v1/me/terms` (success *and*
  error) has `Cache-Control: no-store`. So has every other path under `/api/`
  that does not set its own (`app/security/no_store.py`); only the public read routes are left alone.
- **Format:** snake_case JSON with fixed field sets; request bodies reject unknown fields (422) and
  use strict JSON types (`"true"`, `1` or `"3"` are not booleans/integers).
- **No side effects outside the database:** no Pusher, TTS/music/SFX, Telegram, Discord, OBS or
  replay calls. Overlays pick up setting changes through the public overlay config (30 s cache).
  Phase 9: moderation and overlay-setting changes also write realtime outbox rows in the same transaction;
  the worker publishes them to Pusher ([`realtime.md`](realtime.md)).

## Endpoints
Creator paths are `/api/v1/dashboard/streamers/{streamer}/…`.

| # | Endpoint | Success | Errors |
|---|---|---|---|
| D-R1 | `GET …/settings` | 200 `DashboardSettings` | 401, 403, 404 |
| D-M1 | `PATCH …/settings` | 200 `{settings, changed}` | 400 empty, 403 CSRF/access, 404, 422 |
| D-M8 | `PUT …/name` `{name}` | 200 `{result, name, changes_remaining}` | 400 `name_rejected`, 403 CSRF/access/`owner_only`, 403 `step_up_required` (an administrator: always needs a passkey), 404, 422, 429 `name_change_limit` |
| D-R2 | `GET …/donations?limit=&cursor=` | 200 `{donations, next_cursor, has_more}` | 400 cursor, 422 limit |
| D-R3 | `GET …/donations/stats` | 200 `DonationStats` | 401, 403, 404 |
| D-R4 | `GET …/donations/export.csv?from=&to=` | 200 `text/csv` (attachment, streamed) | 400 range / too many rows |
| D-R5 | `GET …/moderation/queue?status=&limit=&cursor=` | 200 `{donations, pending_count, next_cursor, has_more}` | 400 cursor, 422 status/limit |
| D-M2 | `POST …/donations/{donation_id}/moderation` | 200 `{result, action, previous_status, new_status, donation}` | 404, 409 unpaid, 422 |
| D-R8 | `GET …/moderation/banned-donors` | 200 `{banned_donors, total, truncated}` | – |
| D-M6 | `POST …/moderation/banned-donors/{ban_id}/unban` | 200 `{result, bans_lifted, ban}` | 403 CSRF, 404 |
| D-R6 | `GET …/moderators` | 200 `{moderators}` | 401, 403, 404 |
| D-M3 | `POST …/moderators` | 201 `Moderator` | 409 duplicate, 422 |
| D-M4 | `DELETE …/moderators/{moderator_id}` | 200 `{result, moderator}` | 404 |
| D-M7 | `PATCH …/moderators/{moderator_id}` | 200 `{result, changed, moderator}` | 403 CSRF, 404, 409 removed, 422 |
| D-R10 | `GET …/reserves` | 200 `{reserves}`: per reserve `{kind, amount_inr_paise, rate_bp, applies_to, since, changed_at, reason, release_condition, review_on, review_overdue}`; `reason` is the text written for the creator, never the internal one (migration 0150) | 401, 403, 404 |
| D-R9 | `GET …/agency` | 200 `{partnership}`, null without an agency; otherwise `{agency_name, status, accepted_at, terminated_at}` | 401, 403, 404 |
| D-R7 | `GET /api/v1/me/terms` | 200 `{is_admin, complete, documents}` | 401, 503 |
| D-M5 | `POST /api/v1/me/terms/accept` | 200 `{is_admin, complete, documents}` | 401, 403 CSRF, 404, 409, 422, 503 |
| D-M5b | `POST /api/v1/me/terms/acknowledge` | 200 `{is_admin, complete, documents}` | 401, 403 CSRF, 404, 409, 422, 503 |

Errors use `{"error": "..."}` (FastAPI's `{"detail": [...]}` for 422): 401 `Not signed in`;
403 `Forbidden`, `This creator account is not claimed yet`, `Request origin not allowed`,
`Invalid CSRF token`; 404 `Streamer not found`, `Donation not found`, `Moderator not found`.

## G1 settings
**D-R1 fields:** `slug, name, status, text_approval_required, voice_approval_required, media_approval_required,
telegram_moderation_enabled, discord_moderation_enabled, tts_enabled, tts_language_boost, el_voice_id,
media_upload_enabled, message_min_amount, voice_min_amount, media_min_amount, message_char_tiers, voice_tiers,
brand_color,
alert_box_scale, alert_overlay_id, leaderboard_overlay_id, goal_overlay_id, overlay_adjust_mode,
leaderboard_bg_enabled, leaderboard_widget_enabled, goal_name, goal_target_amount, goal_is_active,
goal_activated_at`. Nullable booleans are served with their column default.

**Per-mode moderation (migration 0046, owner 2026-11-28).** The creator (and a linked account, as for every setting)
has one "require approval" switch per donation mode, as the legacy dashboard's Moderation Settings card had for media:
`text_approval_required` (text messages and plain donations), `voice_approval_required` (audio / voice messages) and
`media_approval_required` (images and GIFs). `false` approves the donation when it is paid; `true` holds it in the
moderation queue. HyperSounds have no switch: they are always auto-approved. Telegram and Discord moderation are
unchanged.
- **Only a text donation carries a message.** A voice message, an image/GIF or a HyperSound carries only the donor's
  name: checkout answers 400 `Only a text donation carries a message`, and the database's
  `donations_attachment_without_message` CHECK refuses the row (donations created before 0046 are exempt). So no
  unmoderated text rides on an auto-approved HyperSound (security audit run-4 NV4-5). The donor name is moderated as
  before, with the donation.
- **They replace `moderation_mode` (Moderation Mode) and `media_moderation_enabled` (Require Approval for Media)**,
  which are no longer served or accepted (422 as unknown fields). 0046 mapped every creator so its behaviour did not
  change (NULL read as the column default, `auto_approve` / true): text = `moderation_mode` was manual; voice and
  media = it was manual, or media moderation was on. The cutover ETL maps each legacy creator the same way
  (`etl.mapping.MODERATION_FROM_LEGACY`).
- **New creators** start with text `false` and voice and media `true` (owner 2026-11-28, "Keep manual approval";
  `app.admin.repository.NEW_CREATOR_MODERATION`, the one place).
- **Later modes** get their own switch the same way.

**The HyperSound option (migration 0047, owner 2026-11-29).** A HyperSound donation picks a library sound, an AI sound
effect or AI music (ElevenLabs), all always auto-approved. The creator's settings:
- `hypersound_enabled`, `ai_sfx_enabled`, `ai_music_enabled`: each choice on or off (all on for new and imported
  creators). `hypersound_enabled` is the creator's own switch for library sounds; the admin-set Custom Soundboard
  eligibility (`soundboard_enabled`, step-up guarded) is a different feature and is unchanged.
- `ai_sfx_min_amount`, `ai_music_min_amount`: the creator's own minimum, `null` = the platform floor (₹50 / ₹150);
  never below the floor, at most 10,000 (400 naming the field).
- `ai_sfx_seconds` (3-10, default 5) and `ai_music_seconds` (5-30, default 10): the length of every generated sound
  (422 outside the range).
`status` is shown, `rejection_reason` never is.

**`goal_activated_at` is server-owned (D-G, 2026-10-29).**
- **Who sets it:** only the server, from the database clock, stored as `timestamptz`, ISO 8601 with an offset in responses. It is never taken from a client.
- **When it is stamped:** in the same locked UPDATE, when a PATCH sets `goal_is_active: true` while the goal was inactive (false or NULL), or while it has no activation time yet (imported rows).
- **When it is left alone:**
  - every other edit, including `goal_name` / `goal_target_amount` changes while the goal is active;
  - a repeated `goal_is_active: true`;
  - deactivation, which keeps the old time.
- **Starting a new goal:** deactivate, then activate again. That restamps it, so public progress counts from the new activation.
- **Sending `goal_activated_at`** (any value, including null) is an unknown field: 422, nothing changed.
- **`changed`** lists `goal_activated_at` when it was stamped, and the realtime `goal-progress` event follows as for any goal setting.

**D-M1** accepts any subset of the 25 writable fields (the legacy `update-streamer-settings`
allowlist minus HyperEmotes and the server-owned `goal_activated_at`, plus the PAY-14 pricing fields, with the two
legacy moderation fields replaced by migration 0046's three switches):

| Field | Rule |
|---|---|
| `text_approval_required`, `voice_approval_required`, `media_approval_required`, `telegram_moderation_enabled`, `discord_moderation_enabled`, `tts_enabled`, `goal_is_active`, `media_upload_enabled`, `overlay_adjust_mode`, `leaderboard_bg_enabled`, `leaderboard_widget_enabled` | JSON boolean, not null |
| `alert_box_scale` | one of 0.75, 1.0, 1.25, 1.5 |
| `goal_name` | trimmed, 1–120 characters |
| `goal_target_amount` | number, > 0 and ≤ 100,000,000 |
| `tts_language_boost` | one of Hindi, English, Arabic, Chinese, French, German, Indonesian, Italian, Japanese, Korean, Portuguese, Russian, Spanish, Thai, Turkish, Vietnamese; case-insensitive, stored with this capitalisation (A2) |
| `alert_overlay_id` | integer 0–16 |
| `leaderboard_overlay_id` | integer 0–15 (the database trigger `validate_overlay_ids` is authoritative, A8) |
| `goal_overlay_id` | integer 0–6 |
| `brand_color` | `#RRGGBB` |
| `el_voice_id` | 10–64 letters/digits; `""` or null clears it (stored as NULL) |
| `preferred_gateway` | GP-07 (migration 0109): `"razorpay"`, `"stripe"` or null (no preference, clears it). Ranking only: it puts that gateway first in a donor's payment options when the donor may use it at all. Show the creator that the donor's country and each gateway's eligibility always prevail: a donor in India or of unknown country sees Razorpay only, and Stripe appears only while it is enabled and ready |
| `message_min_amount` | PAY-14: JSON number in INR, 40 (the text platform floor) – 10,000; stored as `min_text_amount_inr`. Served `null` until set (the floor applies) |
| `voice_min_amount` | PAY-14: JSON number in INR, 150 – 10,000 (owner decision 2026-11-25: voice notes incur paid transcription); stored as `min_voice_amount_inr` |
| `media_min_amount` | PAY-14: JSON number in INR, 100 – 10,000 (owner decision 2026-11-25) |
| `message_char_tiers` | PAY-14: list of `{min_amount, max_chars}` (integers): at most 5; `max_chars` 50–500; `min_amount` 0–10,000; both strictly increasing. `[]` clears it (no character limit) |
| `voice_tiers` | PAY-14: list of `{min_amount, max_duration_seconds}` (integers): at most 5; seconds 5–30; `min_amount` 0–10,000; both strictly increasing. Replaces the creator's `streamer_voice_tiers` rows in the same transaction (inactive rows included); `[]` deletes them, so the platform tiers apply. Served as the active rows (`[]` = platform tiers) |
| `hyperemotes_enabled`, `hyperemotes_min_amount` | not fields: HyperEmotes are discontinued (owner decision D16, 2026-11-13); sending either is a 422 |

The voice and media floors are the new-creator defaults and bind PATCH values only: a creator may raise its minimum but never set it below ₹150 / ₹100. Checkout keeps the platform floors (text ₹40, voice and media ₹0), so a legacy creator already below ₹150 / ₹100 is untouched until it sets a new value.
Types and shapes (a string amount, a missing or extra tier key, a fractional tier amount, null) are 422; a value
outside these rules is `400 {"error": "<field> <rule>"}` (e.g. `message_min_amount must be 40-10000`,
`voice_tiers allows at most 5 tiers`), nothing written. Checkout and the public pricing endpoint read these exact
columns and rows, so a change applies to the next donation. The TTS (`min_tts_amount_inr`) and HyperSound minimums are not writable.

**Migration 0036 (database limits).** Migration 0036 (`0036_creator_pricing_limits.py`) repeats these bounds and
counts in the database. It applies to the runtime roles (`hyperchat_app`, `hyperchat_worker`) only, as 0020's
`streamers_protect_kyc_columns` does, so migrations and the legacy import stay unrestricted:

| Table | Rule in the database |
|---|---|
| `streamers` | `min_text_amount_inr` NULL or 40–10,000, `min_voice_amount_inr` NULL or 150–10,000, `media_min_amount` NULL or 100–10,000 (the PATCH floors), checked only when the statement changes the column |
| `streamers` | `message_char_tiers`: NULL or a JSON array of at most 5 objects with numeric `min_amount` 0–10,000 and `max_chars` 50–500, checked only when it changes |
| `streamer_voice_tiers` | an active row: `min_amount_inr` 0–10,000 and `max_duration_seconds` 5–30, on insert / update (an inactive row is never served, so it is judged when activated) |
| `streamer_voice_tiers` | at most 5 active rows per creator (counted under the creator row lock, `FOR NO KEY UPDATE`) |

They are BEFORE triggers raising `check_violation`, not CHECK constraints: a CHECK, even `NOT VALID`, is
re-checked on every update of a row, so a legacy out-of-range value (a voice minimum below ₹150, say) would block
unrelated settings edits. Checking only a changed column is the PATCH-only rule in the database. The migration
rewrites and validates no existing row, so no existing DEV row can stop it; it grants nothing (the two trigger
functions are revoked from PUBLIC), and the downgrade only drops the two triggers and their functions. Tier ordering
stays an application rule.

An empty body is `400 {"error": "No settings to update"}`; one invalid or unknown field rejects the
whole patch. PostgreSQL compares the new values with the stored ones under a row lock
(`IS DISTINCT FROM`): only differing columns are written, `changed` lists them, and an unchanged
patch writes nothing (`updated_at` is untouched). Changes are logged as
`streamer_settings_updated` (user id, creator id, changed field names).

**D-M8 display name (T19; owner decisions D-M2a, 2026-10-29, and T19-2, 2026-12-03).** `PUT …/name` `{"name": "..."}`
renames the creator; the slug and the creator's URL never change (an unknown field such as `slug` is 422). Only the
**owner or an admin** may do it. A linked account is refused 403 `owner_only`. This is an explicit exception to L7
(D19, linked accounts keep the owner's full power). The owner decided it on 2026-12-03 (T19-2): "Creator owners and
HyperChat administrators can change the creator's display name. Linked accounts cannot change the display name.
Maximum 3 changes per rolling 30 days, including administrator changes. Display-name changes must not affect the
creator's slug or URL. Preserve moderation, validation and audit logging." Rules, in order:
- **Validation (422):** whitespace runs collapse to one space and the ends are trimmed (as admin creation); then 1-100
  characters, with no control, format (zero-width, bidi override), private-use, surrogate or unassigned character.
- **Moderation (400 `name_rejected`):** the name is screened by the checkout donor-text engine
  (`moderate_for_tts(name, None, None, at_checkout=True)`, fail closed). A refused name is never stored or logged.
- **Limit (429 `name_change_limit`):** at most 3 applied changes per creator in any rolling 30 days, counted by the
  database clock under the creator's row lock, so concurrent requests cannot exceed it. Admin changes count too.
- **Result:** `applied` writes `streamers.streamer_name` (and `updated_at`, so G7 revalidation sees the page change)
  and one `streamer_name_changes` row (old and new name, acting user id, `owner` or `admin`) in one transaction;
  `unchanged` (already that name) writes nothing and uses no quota. `changes_remaining` is what is left in the window.
  Audited as `streamer_name_changed` (ids and `owner`/`admin`, never the name). The public page and overlays pick the
  new name up through their 30 s cache.
- **Audit table** (migration 0061): append-only for the API (SELECT, INSERT), nothing for the worker, SELECT for
  readonly; rows go with the creator (ON DELETE CASCADE). Its downgrade refuses while any row exists.

## G2 donations
- **D-R2 list:** paid (`payment_status = 'success'`) and approved or auto-approved donations, newest
  first. Fields: `donation_id, donor_name, amount, currency, amount_inr, message, message_visible,
  has_voice, has_tts, has_hypersound, has_media, media_type,
  moderation_status, created_at, ai_kind, ai_prompt, ai_blocked`. The four `has_*` booleans say that a file is stored,
  never where; `has_hypersound` is a stored HyperSound only, an AI sound is `ai_kind`. To play or show
  one donation's media: `POST .../donations/{id}/media` (`docs/media-access.md`). The moderation queue, the moderation
  result and the admin list carry the same fields. The old names (`voice_message_url`, `tts_audio_url`,
  `hypersound_url`, `media_url`) still come with them, holding only the word `stored` or `null`, never an address: a page
  opened before `has_*` existed tests them to name the kind and offer Play and Show. They are removed in a later PR,
  whose precondition is in the internal design record. The page
  disables Approve when it cannot tell what is attached or a file did not open, to help the moderator. Hidden messages are included (the creator moderates
  them). `ai_kind` (`sfx` / `music`) and the donor's `ai_prompt` (migration 0047) are shown here and in the admin list,
  never on stream; `ai_blocked` is true when moderation blocked the prompt (the alert played silence) and then
  `ai_prompt` is `null`.
  Keyset pagination on `(created_at DESC, id DESC)`: `limit` 1–100 (default 20); `next_cursor` is
  opaque and only valid as returned (a tampered cursor is `400 {"error": "Invalid cursor"}`).
- **Donation list (D-R2) and moderation queue (D-R5) rows, and the moderation result:**
  **PAY-15 stage 5 (additive):** `reversed_inr`, `net_inr` (the stage 4 per-donation figures) and `reversal_flag`: `null`, `reversed` (money was reversed), `dispute_open` (a dispute is open, nothing applied) or `under_review` (held: the frozen `reversed_inr` still counts). Precedence: under_review > reversed > dispute_open. From the donation's accounting state only; never provider references, payment or order ids, reason codes, hold codes or internal flags. All `null` / 0 while accounting is off.
- **D-R3 stats:** `total_revenue_inr, total_donations, today_revenue_inr, month_revenue_inr,
  total_reversed_inr, today_reversed_inr, month_reversed_inr, timezone ("Asia/Kolkata"), as_of` over **every
  paid donation, any moderation status** (legacy semantics). The `*_revenue_inr` fields are **net**
  (Σ `net_inr`), the `*_reversed_inr` fields Σ `reversed_inr`: revenue + reversed = gross. `total_donations` is a
  count and never changes for a reversal. A reversal reduces the bucket of the donation's own `created_at`.
  **Gross, reversed, net (PAY-15 stage 4, `app/payments/figures.py`):** per donation, `reversed_inr = floor(amount_inr_paise × min(applied, captured) / captured) / 100` from the applied refund / lost-dispute reversal of migration 0032 (0 when none: always while `HYPERCHAT_PAYMENT_ACCOUNTING_ENABLED` is off, and for imported donations), rounded down to the paisa before any sum; `net_inr = amount_inr − reversed_inr`. `amount_inr` (gross) is the stored checkout-time value, never re-converted. Today/month are IST calendar buckets. The
  boundaries are computed in Python with the fixed +05:30 offset (Asia/Kolkata has had no DST since
  1945; the legacy dashboard did the same) and passed to SQL: an IST day starts at 18:30:00 UTC on
  the previous day.
- **D-R4 export:** `from` and `to` are `YYYY-MM-DD` IST dates, both included
  (`[from 00:00 IST, to + 1 day 00:00 IST)`), at most 366 days. Paid donations, any moderation
  status, newest first. Columns: `created_at` (ISO 8601 with `+05:30`), `donor_name`, `amount`,
  `currency`, `amount_inr` (gross), then `reversed_inr` and `net_inr` (PAY-15 stage 4, appended so the first five
  columns are unchanged; rows are never removed for a reversal) — no order ids (D6). More than 10,000 rows is
  `400 {"error": "More than 10000 donations in this range: choose a shorter range"}` — the file is
  never truncated (A4). Text cells starting with `=`, `+`, `-`, `@`, TAB or CR get a leading `'`
  (formula injection). Rows are fetched first (the database connection is released) and then
  streamed. File name: `<slug>-donations-<from>-<to>.csv`. Exports are logged as
  `donations_exported` with the row count.

  | Bad input | Response (400) |
  |---|---|
  | missing `from` / `to` | `from is required (YYYY-MM-DD)` / `to is required (YYYY-MM-DD)` |
  | malformed date | `from must be a date in YYYY-MM-DD format` |
  | `to` before `from` | `to must not be before from` |
  | more than 366 days | `The date range is limited to 366 days` |

## G3 moderation
**What a ban does** (owner decision 2026-11-29, "Hold for approval"; security audit run-5 NV5-7). A ban is per
creator and per name (`banned_donors`, compared with `lower()`). It acts on the donation it was given (ban +
reject + hide, table below) and on **every later donation from that name to that creator**: when the payment
completes it is never auto-approved, in any mode (text, voice, media, HyperSound and the `!vaani` celebration
included), whatever the creator's approval switches say. It stays `pending`, flagged `is_donor_banned` in the
queue, is not credited, and plays nothing on the overlay until a moderator approves it. It is not refused at
checkout: the donor pays, and the creator decides. Unbanning (A3) lifts the hold for donations completed after it.
The name is chosen by the donor, so a ban holds that exact name only.

**D-R5 queue:** paid donations by `status` = `pending` (default), `approved` (approved +
auto_approved), `rejected` or `all`; newest first, keyset cursor, `limit` 1–100 (default 50).
Rows are D-R2's fields plus `approved_at`, `approved_by_label` and `is_donor_banned` (an active ban
of the same name, compared with `lower()` — exact, no wildcards). `pending_count` counts paid
pending donations.

**D-M2** body `{"action": "approve" | "reject" | "hide_message" | "unhide_message" | "ban_donor",
"reason"?: ≤ 500 characters}`; `reason` is only used by `ban_donor` (ban reason and audit notes).
`unban_donor` (A3) and `replay` (Phase 10) are not actions here (422).

| Current \ action | approve | reject | ban_donor |
|---|---|---|---|
| pending | → approved; credit | → rejected; hide message | ban + → rejected; hide |
| approved | unchanged | → rejected; hide; **debit** | ban + → rejected; hide; debit |
| auto_approved | unchanged (A5) | → rejected; hide; **debit** | ban + → rejected; hide; debit |
| rejected | → approved; credit | unchanged | ban (status stays); unchanged if already banned |

`hide_message` / `unhide_message` only set `message_visible` (unchanged when already so). A ban is
only added when the donor has no active ban. Approve sets `approved_at` and `audio_scheduled_at` to
now, `approved_by_label` to the user's **username, or "Dashboard"** (never the email, A6), and
clears `approved_by_moderator_id`.

Each action is **one transaction**:
1. `SELECT … FOR UPDATE` the donation by id **and** creator id (otherwise 404);
2. it must be paid, otherwise `409 {"error": "Donation is not paid"}` and nothing is written;
3. the pure `transition()` decides (`backend/app/dashboard/moderation.py`); for `ban_donor` the
   donor's existing ban is checked under a per-creator, per-name advisory lock;
4. update the donation; 5. in that same UPDATE the database credit writer (migration 0031, PAY-15) moves
   `streamer_donator_totals`, keyed by `(streamer_id, lower(donor_name))`, by the donation's credit change
   (its ceiling `COALESCE(creditable_inr, amount_inr)` when it becomes approved, what it had contributed when it
   stops); a debit larger than the total is never floored: the action fails (SQLSTATE `HC002`) and nothing is
   written. Application code never writes totals; 6. insert the ban;
7. insert `moderation_actions` (`action_source = 'dashboard'`, `moderator_name` = the label,
   `notes` = ban reason, `actor_user_id` = the signed-in user, migration 0009); 8. commit.

An action already in effect returns `"result": "unchanged"` and writes nothing — no audit row, no
totals change. Concurrent actions on one donation serialise on the row lock (two simultaneous
approvals credit once); any error rolls everything back.

**D-R8 ban list:** the creator's **active** bans, newest first, at most 500 (`truncated` says more exist; `total`
counts them all). Each ban: `ban_id`, `donor_name`, `banned_by_name`, `reason`, `is_active`, `created_at`,
`unbanned_at`, `unbanned_by_label`.

**D-M6 unban by id** (replaces legacy's per-donation `unban_donor`, which A3 keeps out of D-M2): in one
transaction, every **active** ban of that donor name (exact `lower()`, never `ILIKE`) for this creator becomes
inactive and records `unbanned_at`, `unbanned_by_label` (the actor label) and `unbanned_by_user_id` (migration
0016); the rows are kept as history. Legacy data can hold several active bans of one name, and leaving one active
would keep the donor banned, so all are lifted: `bans_lifted` says how many. Already lifted → `"result":
"unchanged"`, `bans_lifted: 0`. A ban of another creator (or a malformed id) is 404. It takes the same
per-creator, per-donor lock as `ban_donor`, so a ban racing an unban of one donor serialises. A security event
`donor_unbanned` records the user and creator (no donor name). The donation's moderation status is not changed
(legacy behaviour).

## G4 moderators
Moderators are Telegram/Discord identities used by the bots (Phase 11, [`bots.md`](bots.md)); they have no web access.
- **D-R6:** all moderators of the creator, active and removed, newest first: `moderator_id,
  mod_name, telegram_user_id, discord_user_id, role, can_approve, can_reject, can_hide_message,
  can_ban, can_replay, is_active, created_at, last_action_at`.
- **D-M3** `{mod_name, telegram_user_id?, discord_user_id?}` → 201. Compatibility-preserving rules
  (A7): the legacy dashboard and `manage-moderators` only trimmed the values and required a name and
  at least one id, so **no Telegram/Discord format is enforced** (dev data contains non-numeric
  ids). `mod_name` is trimmed, 1–100 characters; each id is an optional string, trimmed, at most 64
  characters, `""` meaning none; at least one id is required. The caps only bound input (the longest
  stored values are a 24-character name and 10/19-character ids). Existing rows are never
  re-validated or rewritten. New moderators get the column defaults; D-M7 edits them.
- **Duplicates (409):** an active moderator of the same creator with the same Telegram id
  (`An active moderator with this Telegram ID already exists`, enforced by the existing
  `streamers_moderators_unique_active` index) or Discord id (`… Discord ID …`, checked under a
  per-creator advisory lock; there is no Discord index because existing data already holds a
  duplicate, which stays untouched). Removed moderators do not count.
- **D-M4:** soft removal (`is_active = false`): `"removed"`, then `"unchanged"` on repeat.
- **D-M7 permission editing** (new in v2: legacy only ever had the column defaults): body with any of `role`
  (`owner` / `moderator` / `viewer`), `can_approve`, `can_reject`, `can_hide_message`, `can_ban`, `can_replay`
  (strict booleans; at least one field, no nulls, nothing else — not `can_manage_mods`, which nothing reads, nor
  names or ids). Exactly what the bots check at click time (`app.bots.permissions`: owner = all, viewer = none,
  otherwise the flags), so it takes effect on the moderator's next Telegram / Discord action. Under the row lock
  the request is compared with the **effective** values (NULL = the column default, as every read does) and only
  differing columns are written: `"applied"` with `changed`, or `"unchanged"`. A removed moderator is 409; another
  creator's moderator, an unknown or malformed id is 404. Concurrent edits serialise (no lost update).
- Additions, removals and permission changes are logged (`moderator_added`, `moderator_removed`,
  `moderator_permissions_changed` with the changed field names).

## G5 legal documents
The documents and their versions live in the database registry (migration 0091); see `docs/legal-acceptance.md` for the
request and response shapes, the error codes and the gate. The version is never a code constant.

## Never returned
Owner/user ids and emails, password or session data, CSRF tokens, `rejection_reason`, Razorpay key
refs, `order_prefix`, `pusher_group`, `api_enabled`, `custom_page_path`, the Discord channel id,
OBS tokens, order ids (`order_id`, `provider_order_id`), `status_token_hash`, `upload_token_hash`,
`legacy_source_table`, `mod_notified`. The only internal ids served are `donation_id` and
`moderator_id` (needed to act on them, D7).

## Intentional differences from the legacy Edge Functions
| Topic | Legacy | v2 |
|---|---|---|
| Moderation implementation | `moderate-donation` (974 lines; dashboard + bot callers) | not ported: a pure state machine + one transaction (D3) |
| Bot moderation path | identified by a moderator id only (S1) | no bot access in Phase 5 (Phase 11) |
| Unpaid donations | could be approved/replayed and credited (S2) | 409 for every action |
| Cross-creator guard | skipped when the donation had no `streamer_id` (S3) | every query scoped by creator id |
| Totals on reject of `auto_approved` | not debited (S5) | debited |
| Approve on `auto_approved` | set `approved`, re-alerted | unchanged (A5) |
| Writes | several statements, errors ignored (S8) | one transaction |
| Audit identity | client-supplied moderator fields (S7) | session user (`actor_user_id`), label = username or "Dashboard" |
| Unban | per-donation action, `ILIKE` on the donor-chosen name (S6) | by ban id (D-M6), exact `lower()`; recorded on the ban row (0016) |
| Side effects | Pusher, TTS/music/SFX, Telegram notifications in the request | none (Phases 8, 9, 11) |
| Settings validation | some fields unchecked (S11); leaderboard overlay 0–16 | strict types for all 21 fields; leaderboard 0–15 (A8); minimum amounts read-only (A1) |
| Stats | all paid rows loaded and re-converted with fixed rates (S12) | one SQL aggregate over `amount_inr`; no average/top-donation fields |
| Export | no date limit, `order_id` included, silently capped at 10,000 | ≤ 366 days, no order ids (D6), 400 above 10,000 rows (A4), formula-safe |
| Pagination | page/offset with exact counts | keyset cursor, `has_more` |
| Terms version | chosen by the client (S14) | server constant; other versions 409 |
| Duplicate Telegram moderator | database error (500) | 409 |
| Responses | included creator `id`, `user_id`, `source_table` | fixed fields, no internal ids beyond D7 |
| Request format | POST with `streamerId`/`action` in the body | REST paths with the creator in the URL |

## Deferred (not in Phase 5)
OBS tokens and replay (Phase 10), soundboard (Phase 6), Pusher broadcasts and the live feed (Phase 9),
TTS/music/SFX on approval (Phase 8), Telegram/Discord moderation and notifications (Phase 11), payouts
(out of scope for V2, checklist D2), Sarvam transcription (D14). The ban list, unban by id (D-R8/D-M6) and moderator permission
editing (D-M7) were deferred too and have since been added in the backend completion phase (above).

## Schema
Migration `0009_moderation_actor` adds `moderation_actions.actor_user_id uuid NULL REFERENCES
users(id) ON DELETE SET NULL` (no table rewrite; existing rows stay NULL; the foreign key is checked
once against the existing all-NULL rows and briefly locks `users` against writes; table grants from
0007 cover the column). No new index: every query uses an existing one (see `backend/app/dashboard/repository.py`).
