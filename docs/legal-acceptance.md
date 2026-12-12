# Legal acceptance (L-A, migration 0091)

Owner launch requirement of 2026-12-08: every creator account explicitly accepts the current legal documents, the
backend enforces it, and every record is kept for audit. The official website (`hyperchat-frontend`,
`src/data/legal/*.json`) is the only source of the texts; V2 stores their hashes and links to the website pages.

## Data

| Object | What |
|---|---|
| `legal_document_kinds` | One row per kind, written by the migration: `creator_terms` (accepted), `privacy_policy` and `refund_policy` (acknowledged: a notice, never consent), all three for creators; `viewer_terms` (accepted; viewers, L-C). |
| `legal_documents` | One row per published version: version, SHA-256 of the file's exact bytes, page (`/terms-and-conditions`, ...), website commit, published and effective times, `requires_acceptance`. Added only by the operator command. An effective time must come after every earlier one of the kind; the first version needs acceptance. |
| `legal_acceptances` | One row per account and document version: key, version and hash (a composite foreign key to the registry row), action, the session that recorded it, user agent (512 characters at most), server time. Written only by `legal_record` with a live session of that account. |
| `terms_acceptances` | The legacy history, kept and imported as before. It never counts as acceptance. From 0091 the runtime roles may only read it (the previous release's accept route fails once 0091 is applied), and deleting an account no longer deletes it. |

All three new tables are append-only for every role (triggers). Records are `ON DELETE RESTRICT` on the account, as KYC
evidence is: an account with records cannot be deleted. The migration, the cutover import, defaults and triggers create
no document and no acceptance.

**Valid record** of a kind: a record, with the kind's action, of the newest *effective* version that needs acceptance,
or of any later effective version. A correction (`--correction`, no new acceptance) keeps earlier records valid; a version
that needs acceptance asks everyone again from its effective time; a future version counts only once effective. A kind
with no effective version is outstanding for everyone (fail closed per document).

## API (for the dashboard)

`GET /api/v1/me/terms` (signed in; open without acceptance):

```json
{
  "is_admin": false,
  "complete": false,
  "documents": [
    {"document_key": "creator_terms", "action": "accepted", "version": "2026-10-24",
     "sha256": "0bd4c21d...", "public_path": "/terms-and-conditions",
     "published_at": "2026-10-23T18:30:00Z", "effective_at": "2026-11-06T18:30:00Z", "satisfied": false},
    {"document_key": "privacy_policy", "action": "acknowledged", "...": "..."},
    {"document_key": "refund_policy", "action": "acknowledged", "...": "..."}
  ]
}
```

`version`, `sha256`, `public_path`, `published_at` and `effective_at` are `null` for a kind with no effective version.
`complete` is always `true` for an administrator.

`POST /api/v1/me/terms/accept` (kinds with action `accepted`) and `POST /api/v1/me/terms/acknowledge` (action
`acknowledged`), with CSRF, body `{"document_key": "...", "version": "...", "sha256": "<64 lowercase hex>"}`: exactly
the version and hash the account was shown. Answer: the same object as GET. Idempotent. One request per document: the
screens show the terms with their own unticked box or button, and each notice separately.

| Status | `code` | When |
|---|---|---|
| 401 | (none) / `no_session` | not signed in, or the session is no longer live |
| 404 | `legal_document_unknown` | no such kind |
| 409 | `legal_wrong_action` | `accept` on a notice, or `acknowledge` on terms |
| 409 | `legal_not_published` | the kind has no effective version |
| 409 | `legal_version_mismatch` | not the current version or not its hash (reload the status) |
| 422 | (FastAPI) | body shape |
| 503 | `legal_registry_unavailable` | the registry cannot be read |

**The gate.** Every creator route (`require_streamer_access`: `/api/v1/dashboard/streamers/{streamer}/...`,
`/api/v1/streamers/{streamer}/...`) and the session path of `POST /api/v1/realtime/pusher/auth` (and the
worker sends dashboard events only to sessions that pass the same check) answer, for any account
but an administrator acting as administrator (owners and linked accounts alike, each with its own records):

```json
403 {"error": "Please review the current legal documents first", "code": "legal_acceptance_required",
     "outstanding": [ <documents as above, satisfied false> ]}
```

or `503 legal_registry_unavailable` when the registry cannot be read. Open without acceptance: `/api/v1/auth/*`
(session, sign-out, password, email, MFA), `/api/v1/me/terms*`, `GET /api/v1/me/onboarding`, `GET /api/v1/me/streamers`
and `/api/v1/me/kyc*` (KYC may be needed to pay out money already earned). `tests/legal/test_legal_routes.py` walks
every route: a new session route fails until it is classified.

**Activation.** A new creator's first activation (pending to active, by an administrator or automatically) needs its
owner's valid records: the database refuses it otherwise (trigger `streamers_legal_activation`, SQLSTATE `HCL01`; the
admin API answers `409 legal_acceptance_required`; `onboarding_activation_block` and the checklist row `legal_accepted`
show it first). An ownerless creator is refused. Creators already active are never deactivated, and reactivating a
suspended creator never asks.

**Money is untouched.** The gate reads nothing of donations, webhooks, accounting, the ledger, balances, payouts, holds
or OBS delivery, and none of them reads the legal tables (tested). An existing creator who has not signed in keeps the
public page, incoming donations, overlay delivery and any pending payout.

## Operator commands (owner role; nothing runs automatically)

```sh
# publish one version (reads the file from the clone's object database at the commit; LF bytes; refuses a CR)
python -B -m app.legal.operator publish --repo <hyperchat-frontend clone> --commit <sha> \
    --document creator_terms --version 2026-10-24 \
    --published-at 2026-10-24T00:00:00+05:30 --effective-at 2026-11-07T00:00:00+05:30 \
    --operator <label> --dsn "<migrator conninfo>" [--correction] [--dry-run]

# release gate for both repositories: exit 0 when every kind's file at the commit equals the newest registry row
python -B -m app.legal.operator check --repo <clone> --commit <sha> --dsn "<hyperchat_readonly conninfo>"
```

The JSON's `published` / `effective` dates must equal the dates of the arguments, and its `slug` the file name (the page).
At `hyperchat-frontend` 57a072f the files hash to: `terms-and-conditions.json` 0bd4c21d...b0e4, `privacy-policy.json`
1a0de1e6...0536, `viewer-terms.json` c0d0299f...7ce1, `cancellation-refunds.json` 6e42b728...7d1b. Until the operator
publishes the creator documents, every non-administrator dashboard answers 403 (donations and overlays keep working).

**Deploy order (DEV):** apply 0091, then publish the four documents, then check `GET /api/v1/me/terms`; otherwise
creators face a gate they cannot pass.

**Cutover order:** publish the documents only AFTER the legacy import. `legal_documents` is not one of the loader's
seeded tables, and the import (`database/etl/rehearsal.py`) refuses a target where any other table holds rows ("the
target is not fresh"), so documents published first make the load refuse.

## Viewer Interaction Terms at checkout (L-C, migration 0092)

The donor confirms the current Viewer Interaction Terms on the donation page; the record lives with the donation
intent (`donation_intents.viewer_terms_document_id`, `_version`, `_sha256`, `_accepted_at`), for Razorpay and Stripe
alike. A later attempt of the same intent (another way to pay) keeps the intent's record. Donations, webhooks,
accounting, the ledger and payouts are not changed, and nothing is backfilled.

`GET /api/v1/public/legal/viewer-terms` (anonymous, `Cache-Control: public, max-age=60`):

```json
{"required": false,
 "viewer_terms": {"version": "2026-10-24", "sha256": "c0d0299f...", "public_path": "/viewer-terms",
                  "effective_at": "2026-11-06T18:30:00Z"},
 "privacy_policy": {"version": "2026-10-24", "public_path": "/privacy-policy"}}
```

`viewer_terms` / `privacy_policy` are `null` while no version is in effect. The Privacy Policy is a separate notice link
on the page: it is never part of the confirmation and carries no hash to send back.

`POST /api/v1/public/streamers/{slug}/donations` takes an optional `"viewer_terms": {"version": "...", "sha256":
"<64 lowercase hex>"}`: exactly what the donor was shown and confirmed (its own unticked box). The server checks it
before any Razorpay order or Stripe session is created, and the database checks it again when the intent is written
(trigger `donation_intents_viewer_terms_guard`), then stamps the registry row and the server's time itself.

| Status | `code` | When |
|---|---|---|
| 409 | `viewer_terms_required` | the switch is on and the body has no `viewer_terms` |
| 409 | `viewer_terms_version_mismatch` | not the version and hash in effect now, or none is in effect |
| 422 | (FastAPI) | the field's shape |

After either 409, refetch the status with `cache: "no-store"` (the GET is cached for 60 seconds, so a normal refetch can return the same old version and fail again), show the terms again and ask for a new confirmation.

**The switch (chosen: an explicit operator switch, off by default).** While it is off, a checkout without the field is
accepted as before (a confirmation sent anyway is checked and recorded). Turned on, every new intent needs it. It is
off by default so that deploying 0092 never stops donations on DEV; production checkout opens only while it is on and a
version is in effect (`app.launch_gate.launch_readiness`: `viewer_terms_not_required`, `viewer_terms_not_published`).
The operator, as the owner, after publishing the `viewer_terms` document:

```sql
SELECT public.legal_set_viewer_terms_required(true, '<operator>', '<owner approval reference>');
SELECT public.legal_set_viewer_terms_required(false, '<operator>', '<reference>');  -- back to optional
```

It refuses to switch on while no `viewer_terms` version is in effect. Every change is an append-only
`legal_viewer_terms_switch` row; the newest row is the state. **Deploy order:** apply 0092, publish `viewer_terms`,
ship the donor page that sends the field, then switch on.
