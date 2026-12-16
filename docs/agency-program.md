# Partner Program (agencies)

The Partner Program lets agencies, esports organisations, talent managers and creator networks bring **new** creators
to HyperChat (PDP v2.1, owner-approved; binding decisions CR-07..CR-11). It is not the ClipWave partner API
(`/api/v1/partner/*`, `docs/partner-api.md`): that keeps its name, routes, `x-api-key` keys and tables, and nothing in
the agency programme accepts a ClipWave key.

Status: **G01 (applications and approval)** is built. Agency accounts and sign-in, invitations and affiliations follow
in their own migrations. Commission accrues in shadow only (migration 0073, below). Invoicing (migration 0074,
below) is built fail-closed: nothing is invoice-eligible yet and nothing can become payable; no payout or payment record
exists.

## Applications (G01)

`POST /api/v1/public/agency-applications` (public, no cookies):

- Guards as for creator signups: an Origin in the donor tier, 5 per hour per client address, then the body.
- Body (unknown fields refused): `organization_name`, `organization_type` (`agency`, `esports_organization`,
  `talent_manager`, `creator_network`, `other`), `country_code` (ISO 3166-1 alpha-2), `representative_name`,
  `contact_email`, optional `website` and up to 5 `social_links` (https only), `description` (up to 2000 characters,
  line breaks allowed), and the accepted terms: `terms_version`, `terms_sha256`, `accept_terms: true`.
- The terms must be exactly `HYPERCHAT_AGENCY_TERMS_VERSION` and `HYPERCHAT_AGENCY_TERMS_SHA256` (the SHA-256 of the
  text the frontend shows); both are recorded with the application. While either is unset the form answers **503**:
  the programme is closed until the operator configures the owner's terms.
- One open or approved application per address. A repeat gets the same `201 {"status": "received"}` and stores
  nothing. A rejected applicant may apply again; the new application is a new row and the old one keeps its history.
- The form creates no account and no agency.
- **Emails** (template `agency-application-status`, category `onboarding`). After every accepted form the address is
  told the status of its newest application, at most 3 times an hour. So a repeat gets the current status by email,
  while the answer on the site stays the same for everyone. An approval or a rejection sends one more. The email never
  gives the rejection reason, the organisation's name or anything another application or agency could be guessed from.
  All are sent after the response: a failed one is logged (`agency_application_notice_failed`) and not retried.
  **Unconfirmed addresses** (owner decision Q-59, 2026-12-15): the form may email an address nobody has confirmed yet,
  for these transactional application emails only, never marketing, and only with the limits above: the Origin check, 5
  forms per hour per client address and 3 emails per hour per email address.

Admin review (admin session and CSRF, admin tier):

| Route | Effect |
|---|---|
| `GET /api/v1/admin/agency-applications?status=submitted\|approved\|rejected\|all` | the queue, newest first |
| `GET /api/v1/admin/agency-applications/{id}` | one application, its review events and its agency |
| `POST /api/v1/admin/agency-applications/{id}/approve` | step-up `agency.application.approve` on `agency-application:{id}` with `{email, organization_name}`; creates one **active** agency. Grants no payout, rate or invoice right |
| `POST /api/v1/admin/agency-applications/{id}/reject` | `{reason}` (required, at most 500 characters) |

The database owns the rules: hyperchat_app may insert only an application's own columns and read; the review
columns, the agency and the append-only review events are written only by the SECURITY DEFINER functions
`agency_application_approve` and `agency_application_reject` (EXECUTE hyperchat_app only). Both check for an active
admin and lock the application, so concurrent decisions serialise; approval claims the step-up grant at its own write.

## Agency accounts and the portal (G02)

An agency's owner is a **separate identity**, not a HyperChat user account: `agency_accounts` (one owner per agency in
V1), `agency_owner_invites`, `agency_sessions`. Nothing that signs in a creator, donor, admin or ClipWave key reads
these tables, and the portal reads none of theirs. A person who owns a creator and an agency has two accounts with
two passwords (OD-P3's recommendation holds by construction). The design input (04 §4) proposed `users` rows plus a
membership table; separate tables were chosen so the main sign-in, session, Google and admin paths stay untouched.

Configuration:

- `HYPERCHAT_AGENCY_ORIGINS`: the portal's origin, e.g. `https://partners.hyperchat.space`. Startup refuses it if it
  overlaps any other tier (frontend, admin, session, donor, overlay) or is a development origin in production. Unset,
  every `/api/v1/agency/*` route answers 503; there is no fallback.
- `HYPERCHAT_AGENCY_SESSION_COOKIE_NAME` (default `__Host-hc_agency`, SameSite=Strict): must differ from the main
  session cookie.
- The portal needs the `hyperchat_auth` connection (`HYPERCHAT_DB_AUTH_USER`).

Routes:

| Route | Who | Effect |
|---|---|---|
| `POST /api/v1/admin/agencies/{id}/owner-invite` | admin, step-up `agency.owner.invite` on `agency:{id}` with `{email}` | emails a 7-day single-use link to the approved application's contact address (a resend revokes the open link; refused once the agency has an owner) |
| `GET /api/v1/admin/agencies[/{id}]` | admin | agencies with their owner account and latest owner invitation state |
| `POST /api/v1/agency/auth/invites/accept` | agency origin | `{token, password}`: creates the owner account and signs it in |
| `POST /api/v1/agency/auth/login`, `GET /auth/session`, `POST /auth/logout`, `GET /me` | agency origin | the portal session; writes need the session's CSRF token |
| `POST /api/v1/agency/auth/password/forgot` | agency origin | `{email}`: always 202 with the same text; a link (1 hour, single use) is mailed to an active owner account of an agency that is not closed (migration 0079) |
| `POST /api/v1/agency/auth/password/reset` | agency origin | `{token, new_password}`: sets the password and revokes every agency session of the account; never touches a HyperChat (creator) account |

Isolation rules (tested in `backend/tests/agency/test_agency_portal_db.py`):

- An agency route answers only an agency session; a request carrying an Origin must carry the agency tier's.
- CORS: `/api/v1/agency/*` is credentialed for the agency tier only; the agency tier is credentialed nowhere else.
- A ClipWave `x-api-key` is meaningless on every agency route; an agency session is meaningless on `/api/v1/partner/*`,
  the creator dashboard and the admin routes; a main session token under the agency cookie's name, or the reverse,
  resolves nothing.
- Database: no runtime role inserts an account (only `agency_owner_invite_accept`, EXECUTE `hyperchat_auth`); only
  `hyperchat_auth` can read a password hash or token hash; a session can only slide while live or be revoked once.
- An inactive account's sessions stop resolving immediately, and so do an agency's when its access becomes `none`.
- Access (migration 0080) is one database rule, `agency_portal_access(agency)`, used by sign-in, the session insert,
  every request and the password reset:
  - `full`: an active or suspended agency.
  - `restricted`: an agency closed not for cause (OD-P5). Only the balance and invoice routes answer (`GET /me`,
    `GET /auth/session`, `POST /auth/logout`, `GET /invoices`, `POST /invoices/documents`, `POST /invoices`,
    `GET /invoices/{id}/document`); every other agency route answers 403 `agency_restricted`, a new route included.
  - `none`: no sign-in, no reset link, no session, for an agency:
    - closed for cause, whatever the owner decides;
    - closed while an agency-wide hold is open, or while its newest decision is `withheld` with no reinstatement of the
      agency after it (a `released` decision, or a reinstatement after `withheld`, gives restricted access back);
    - closed with no readable closure record.

### Suspension, reinstatement and holds (migration 0080; OD-P4, OD-P5)

| Route | Step-up | What it does |
|---|---|---|
| `POST /api/v1/admin/agencies/{id}/suspend` `{cause, note}` | `agency.suspend` `{cause}` | active -> suspended. The portal stays; no new creator invitation, no invoice upload or submission, no approval. Commission keeps being recorded, on hold. Cause `for_cause` opens an agency-wide hold |
| `POST /api/v1/admin/agencies/{id}/reinstate` `{note}` | `agency.reinstate` `{}` | suspended -> active; refused (409) while an agency-wide hold is open. Lifts no held commission by itself |

- **Holds** (`agency_for_cause_holds`, append-only) cover a whole agency or one partnership. They are opened by:
  - a `for_cause` suspension or closure (the whole agency);
  - a `for_cause` termination of one partnership (that partnership only);
  - the owner, at any time, with a note (also on a closed agency, where an agency-wide hold ends the restricted portal
    until the owner releases it, and revokes live sessions);
  - the 0080 backfill, for every for-cause closure and termination recorded before it.
- **While an agency-wide hold is open:** no invoice submission or approval and no reinstatement.
- **Owner decisions** (`agency_for_cause_decisions`, owner-only, append-only, the newest governs) are `released` or
  `withheld`.
  - `withheld` keeps every accrual the hold covers, posted up to the decision, blocked; that includes accruals recorded
    as `accrued`. Nothing is cancelled, and a later `released` decision supersedes it.
  - A for-cause closure stays locked out whatever is decided.
- **Hold lifts** are owner-only, through `agency_commission_hold_lift(agency, basis, event, decision, donations[],
  expected_count, expected_net_minor, note)`, bound to explicit accruals.
  - The count and net (one currency) must match the owner's expected figures.
  - Every accrual must have an affiliation proven active at checkout (`agency_affiliation_was_active`, a G7 seam that
    answers false today). Every lift is therefore refused until G7.
  - `affiliation_not_active` is lifted only by the basis `active_at_checkout` (no event or decision; the agency active
    or restricted): a donation checked out while the partnership was active but posted after its termination. That
    basis lifts nothing else, and it too needs the G7 proof, so it is refused today.
  - `agency_commission_held(agency)` lists what is still blocked and why.
- **For the funds work:**
  - `agency_commission_block_reason(donation)`: NULL, or `unknown_accrual` | `for_cause_hold` | `withheld` |
    `agency_suspended` | `agency_closed` | `affiliation_not_active`. The invoice balance counts only NULL.
  - `agency_funds_hold(agency)`: NULL | `suspended` | `for_cause_hold`.
  - `agency_portal_access(agency)`.
  - None of these replaces eligibility or the G7/G8 checks.

Not built yet: a second agency user. The organisation's name is changed by an administrator only (no route yet).

## Creator invitations, affiliations and existing-creator protection (G03; G04's email/account half)

Agency side (agency session, agency origin, CSRF):

| Route | Effect |
|---|---|
| `POST /api/v1/agency/invitations` `{email}` | an invitation for one creator, **bound to that email** (OD-P6's recommendation), 14 days, single use. The link `<public site>/apply?agency_invite=<token>` is returned once and never stored (SHA-256 only). One open invitation per address; 50 per agency per day. Active agencies only |
| `GET /api/v1/agency/invitations` | this agency's invitations: the address it entered, dates and a status: `active`, `redeemed`, `expired`, `revoked` or `closed` |
| `POST /api/v1/agency/invitations/{id}/revoke` | revoke an open invitation |

An agency never learns why an invitation closed or anything about another person: a redemption the protection refused
shows `closed`; one waiting for admin review shows `redeemed`.

Redemption (`agency_invitation_redeem`, a database function): locks the invitation, refuses a used, revoked or expired
one, an inactive agency, an application whose address differs from the invitation's, or one already affiliated; then
records the affiliation with the creator's accepted agreement (version and SHA-256) and the protection outcome, in
one transaction (concurrent redemptions of one link: exactly one wins). **POST /api/v1/public/signups does not call it
yet**: the CR-07 wiring waits for owner decisions OD-P1, P2, P3 and P6.

Existing-creator protection, email/account half (`agency_creator_match`, owner only):

| Outcome | When | Affiliation |
|---|---|---|
| `exact` | the address is a HyperChat account's, or another creator application's | `refused` (the affiliation only; OD-P2) |
| `ambiguous` | only a folded form of the address (case, Unicode compatibility forms, dots and `+tags` of the local part), the mobile number (last 10 digits), YouTube channel or Instagram handle matches an account or application | `needs_admin_review` |
| `none` | no match | `pending_identity` |

The KYC identity half (CR-07..CR-11 "plus verified KYC identity") needs G7 evidence and is not built: no affiliation
state beyond `pending_identity` exists, so no affiliation can take effect. Its cross-creator identity check is
0082's `agency_identity_verdict(signup)` (docs/kyc.md, "PAN identity matching"): owner-only, disabled today, so it
answers `unavailable`; activation may proceed only on `none`, and no agency ever sees the verdict or a case.

**Requirement on F2 (#285, not changed here).** In one transaction, as the schema owner: first
`SELECT public.kyc_identity_match_cases_open(<creator owner's user id>)` (it takes the 0082 advisory lock, held to
commit, and opens any case still missing, for example for a creator page created after the fingerprint), then read
`agency_identity_verdict(signup)`, then activate only on `none`. The lock must be held from the verdict to the
activation, so no fingerprint is recorded in between. On any other answer F2 refuses, writes nothing else, and
**commits** (never rolls back) so the opened cases stay for the owner's review.

Admin: `GET /api/v1/admin/agency-affiliations?state=needs_admin_review|pending_identity|refused|all`, `GET .../{id}`
(with events), `POST .../{id}/resolve` `{decision: clear|refuse, note}`. Clearing needs step-up
`agency.affiliation.clear` on `agency-affiliation:{id}` with `{}` and moves it to `pending_identity`; refusing closes it.
A refusal is re-applied after a whole-database restore (docs/backup-recovery.md).

## The agency profile and contacts (migration 9011, placeholder number; PDP 2.0 section 4.2 "Organization settings")

An agency owner sees and edits only its own organisation. There is no directory and no public page: the profile is
private to the owner and to administrators.

| Route | Who | Effect |
|---|---|---|
| `GET /api/v1/agency/profile` | agency session | the owner's own profile: `organization` (name, country, status: read only), `website`, `social_links`, `description`, `contact` (`name`, `email`, `phone`), `logo` (a signed link or `null`) |
| `PATCH /api/v1/agency/profile` | agency session + CSRF | changes only the fields sent; answers the profile and `changed` (the field names that really changed) |
| `PUT /api/v1/agency/profile/logo` | agency session + CSRF | the request body is the image; sets or replaces the logo |
| `GET /api/v1/admin/agencies/{id}/profile` | admin | the same profile and the last 50 changes (when, and which fields: never a value) |

- **Editable:** `website` (https only, up to 300 characters, `null` removes it), `social_links` (up to 5 https links, `[]`
  removes them), `description` (1-2000 characters, line breaks allowed) and **one** contact, sent whole as
  `contact: {name, email, phone?}` (a phone is digits, spaces, `+`, `()` and `-`). These are the application form's
  rules (`app.agency.applications`), shared by both.
- **Read only:** the organisation's name, country and type and the representative. Creators accepted a named agency, so a
  name change stays with an administrator and is not built here. Any other field in a `PATCH` is refused (422).
- **The contact address is a profile field only.** It never changes the sign-in address (`agency_accounts.email`) or the
  application's address (the owner invitation's), and the two stay as they were.
- **Access `full` only** (an active or suspended agency; `agency_portal_access`, 0080). A restricted agency gets the
  existing 403 `agency_restricted` (these routes are not on the restricted allow-list), a locked-out one has no session.
  The database checks the same rule again.
- **Logo:** the picture checks and re-encoding of a creator's profile picture (`app.onboarding.images.process`, kind
  `profile`: JPEG, PNG or WebP up to 5 MB, 40 megapixels, EXIF orientation, no metadata kept) into WebP variants of 1024
  and 256 pixels at `agency-assets/<agency uuid>/logo/<sha256>.webp` in the **private media bucket** (no public URL, no
  new bucket, no new setting). The original is never stored. Every response shows a freshly signed link valid **10
  minutes** (`expires_in`); the generic picture signer never signs an agency logo. A replaced logo's objects are deleted
  (never an object the new logo shares); a failed upload deletes what it created. Ten upload attempts per agency per day
  (refused ones included). Without the media store: 503.
- **Audit:** every change writes one `agency_profile_events` row (append-only for every role): the agency, the owner
  account and the **names** of the changed fields (`website`, `social_links`, `description`, `contact_name`,
  `contact_email`, `contact_phone`, `logo`), never a value. A request that changes nothing writes nothing.
- **Database:** `agency_profiles` (one row per agency, seeded from the approved application by a trigger and, for older
  agencies, by the migration) and `agency_profile_events`; no runtime role writes either. The two definers
  `agency_profile_update` and `agency_profile_logo_set` (EXECUTE `hyperchat_app` only) check an active owner account and
  portal access, lock the agency row `FOR SHARE` and then the profile row. The logo keys must be this agency's own
  `agency-assets/<its uuid>/logo/<sha256>.webp`.
- A restore keeps no record of a profile change made after its point; the owner changes it again. Nothing here removes
  an authority, so there is no re-apply row.

## The agency dashboard

`GET /api/v1/agency/dashboard` (agency session, agency origin) returns the agency's **own aggregates only**, counted in
SQL for the session's agency:

- `invitations`: `active`, `redeemed`, `closed`, `expired`, `revoked`, `total`;
- `affiliations`: `pending`, `active`, `closed`, `total`.

Review stages are not visible: an ambiguous match waiting for an admin and a clean one waiting for the KYC check are both
`pending`, and a refusal is `closed`, so the agency learns nothing about another person. No creator name, KYC detail,
donation or money figure appears (CR-20); commission figures come with the ledger lane.

## The creator's view

`GET /api/v1/dashboard/streamers/{streamer}/agency` (the creator's owner, a linked account or an administrator, as every
creator route) returns that creator's own partnership, or `null` when it did not join through an agency:

- `agency_name`;
- `status`: `pending`, `active`, `closed` (refused) or `terminated`. Review stages are one `pending`, as for the agency;
- `accepted_at`: when the creator accepted the partnership agreement;
- `terminated_at`: when an administrator ended the partnership.

It never shows a commission figure, the cause of a refusal or termination, a match result, another creator or anything
about the agency beyond its name. It is read only; asking to end the partnership is a separate route (below).

## Termination requests (migration 9012, placeholder number; PDP v2.0 section 3.4)

"Either agency or creator may request termination; an authorized HyperChat admin decides and records effective time."
The creator keeps its account, donations and normal operation.

| Route | Who | Effect |
|---|---|---|
| `POST /api/v1/agency/invitations/{invitation_id}/termination-request` `{reason?}` | agency session + CSRF, access `full` | asks to end the partnership the invitation created (the portal names a partnership by its invitation); 201 |
| `GET /api/v1/agency/termination-requests` | agency session | the agency's own requests: `id`, `invitation_id`, `state`, its own `reason`, the dates |
| `POST /api/v1/agency/termination-requests/{id}/withdraw` | agency session + CSRF | withdraws its open request |
| `GET`, `POST`, `POST .../withdraw` `/api/v1/dashboard/streamers/{streamer}/agency/termination-request` | **the creator's owner only** (a linked account, an administrator or anyone else: 403 `owner_only`) | the same for the creator: the latest own request or `null`; ask `{reason?}`; withdraw the open one |
| `GET /api/v1/admin/agency-termination-requests?state=open\|withdrawn\|approved\|refused\|closed\|all`, `GET .../{id}` | admin | the queue and one request, with the side, reason, agency and partnership state |
| `POST .../{id}/approve` `{note}` | admin, step-up `agency.affiliation.terminate` on `agency-affiliation:{id}` with `{cause}` (`agency_request` or `creator_request`) | ends the partnership **now** (0070's termination, called in the same transaction); the approval and the termination share one timestamp |
| `POST .../{id}/refuse` `{note}` | admin, step-up `agency.termination_request.refuse` on `agency-termination-request:{id}` with `{}` | the partnership continues unchanged |

- **A request alone changes nothing:** no effect on the rate in force, accrual, invoices, holds, payouts or the
  partnership's state. Earned commission stays as OD-P5 says (0070).
- **One open request per partnership and side**, enforced by a partial unique index (`state = 'open'`). A side's answer
  never depends on the other side, so neither learns that the other asked; both may be open at once. Approving one ends
  the partnership and moves the other to `closed` in the same transaction.
- **The other side never sees a request or its reason:** the agency lists only the agency's own requests and the creator
  reads only the creator's. A requester sees its own request's state, its own reason and the dates, **never the
  administrator's note**. After an approval the other side sees what it sees for any termination: the partnership
  `terminated`, no cause.
- **States:** `open` -> `withdrawn` (the requester), `approved` or `refused` (an administrator, with a note) or `closed`
  (the partnership ended another way first: an administrator's termination, an agency closure, or a refusal of an
  ambiguous match; a trigger on `agency_affiliations` closes it in the same statement). A row moves once and is never
  rewritten or deleted, whoever asks (a guard trigger; no runtime role writes the table).
- **Who may ask:** the agency's owner account while the agency's portal access is `full`; the creator's owner (the user
  that owns the creator). A partnership that is refused or terminated cannot be asked about (409 `not_requestable`).
- **Races:** the locks are always taken in 0070's order (agency row, partnership, request last). An approval racing another
  termination, a withdrawal or an agency closure ends the partnership exactly once: the loser answers `not_open` or
  `not_terminable`. The cause comes from the stored request's side; a request decided, withdrawn or closed meanwhile
  terminates nothing and leaves the grant unspent.
- A refusal is a step-up action of its own; an approval needs no second passkey (it is 0070's termination).
- Restore: see `docs/backup-recovery.md` ("Agency termination requests").

## Commission rates (migration 0068, fail-closed)

An admin sets the negotiated commission rate of one affiliation (one agency, one creator):
`GET|POST /api/v1/admin/agency-affiliations/{id}/commission-rates`. The POST needs step-up `agency.commission.set`
on `agency-affiliation:{id}` with `{rate_bp, effective_from}` (epoch seconds). Rates are effective-dated and prospective
only (a future start within 366 days, after the latest rate), never edited, and each records the previous rate, the
admin and the reason. Nothing accrues, posts or pays here: accrual belongs to the ledger lane.

The ceiling rule: `rate_bp <= min(ceiling_bp, creator fee_bp)`, where the creator fee is the shared ledger's
per-creator fee (L-FEE-1, migration 0067; 11 % when none is recorded) **in force at the rate's effective_from**.
- **Ceiling (OD-P8-1, migration 0081):** 1100 bp, and a CHECK keeps it at or below 1100 (the owner may lower it).
- **Refusals:** `no_ceiling` (the owner cleared it), `above_ceiling`, `zero_fee_creator` (a 0 % creator gets no
  commission, L-AGENCY-1 (a)), `above_platform_fee` and `platform_share_unknown` (no creator exists yet for the
  affiliation).
- **A later fee cut** below a configured rate is not refused: accrual clamps per donation to min(rate, snapshotted fee),
  and `agency_commission_rate_at` returns the configured rate **unclamped**.

### Margins (migration 0081, OD-P8-2)

The break-even is calculated, never hardcoded: `break_even_bp = creator fee_bp - cost_bp`, and `margin_bp =
break_even_bp - rate_bp`. Both may be negative. Every new rate records its fee, cost, the cost pair and rows used, its
break-even and its margin (`agency_commission_rate_margins`); the GET shows them per rate.

- **Cost inputs** (`agency_margin_cost_inputs`, owner-only, append-only, the newest per provider, currency and
  component governs):
  - Components: `gateway`, `fx`, `settlement`, `other`. A pair is complete only when all four are recorded (0 only
    when recorded as 0).
  - `cost_bp` is the full effective cost, taxes and any fixed fee included, rounded up. The evidence must say how a
    fixed fee was converted to basis points and at what donation size, and whether the provider returns its fee on a
    refund.
  - Pairs in use: every pair with a cost row and every pair with ledger postings. No pair: `no_cost_inputs`; any pair in
    use incomplete: `cost_inputs_incomplete`; otherwise the worst pair (the highest total) prices every new rate.
  - No cost figure ships with the migration: every rate is refused until the owner records them.
- **Loss-making rates** (`margin_bp < 0`) need the affiliation's newest owner approval
  (`agency_commission_loss_approvals`, owner-only, append-only): `rate_bp <= max_rate_bp`, `margin_bp >= min_margin_bp`
  (the worst margin the owner accepts), and not used by another rate. A newer row approving nothing withdraws an unused
  one. Otherwise `loss_not_approved`.
- **Admin views** (nothing of this reaches the agency portal or a creator):
  - `GET /api/v1/admin/agencies/{id}/margins`: per partnership and currency, the donations, gross, platform share,
    commission (the held part separately: still owed; held means 0080's `agency_commission_block_reason()` is set, so
    a lift or a decision moves it), estimated cost and margin, in that currency and in INR from the recorded INR
    amounts. The cost is taken on the gross as recognized, before any refund, because nothing shows that a provider
    returns its fee on a refund; platform and commission are net of refunds, so a fully refunded donation's margin is
    minus its cost. Donations on a pair without complete costs are counted as cost unknown, never costed at 0, and
    left out of the margin. The summary: per currency (never mixed) and an INR total; an agency's net is the sum of its
    partnerships' margins and its loss the sum of the negative ones only. The cost is an estimate until settlement data
    exists.
  - `GET /api/v1/admin/agency-affiliations/margin-warnings`: the renegotiation warnings, `fee_below_rate` (the
    creator's fee now below the rate in force), `margin_below_approved` (the margin now below zero, or below the
    approved minimum, at current costs) and `margin_unknown` (a pair in use has incomplete costs, so no margin can be
    calculated; `cost_bp` and `margin_bp` are null). A missing margin is never silent.
- **OD-P8-3 is not finished:** the warnings are a view only. Alerting admins is the 0088 monitor's, reading
  `agency_commission_margin_warnings()`.

## Ending a partnership (termination and agency closure, migration 0070)

- `POST /api/v1/admin/agency-affiliations/{id}/terminate` `{cause, note?}` (admin, step-up
  `agency.affiliation.terminate` on `agency-affiliation:{id}` with `{cause}`): one partnership ends now, final, history
  kept. `cause` is a closed set: `creator_request`, `agency_request`, `admin_decision` (ordinary ends) or `for_cause`
  (fraud, breach: recorded apart because OD-P5 option (c) treats it differently; no effect is applied here). No
  commission rate is in force from that moment and none can be set afterwards. The agency sees the invitation as
  `terminated`.
- `POST /api/v1/admin/agencies/{id}/close` `{cause, note}` (admin, step-up `agency.close` on `agency:{id}` with
  `{cause}`; cause `agency_request`, `admin_decision` or `for_cause`): the partnership with an agency as a whole. In one
  audited transaction, after locking the agency's open invitations and then the agency row (the order a redemption
  takes, so the two never deadlock), the agency becomes `closed`, every open partnership is terminated (cause
  `agency_closed`; the closure's own cause is on `agency_status_events`), every open creator and owner invitation is
  revoked, and every live portal session is revoked. A redemption racing the closure either finishes first (and its
  partnership is terminated with the rest) or finds its invitation revoked; a sign-in racing it writes no session (a
  trigger on `agency_sessions` takes the agency row FOR SHARE and refuses a closed agency). The owner cannot sign in
  again. `agency_status_events` records who, when, the cause, why and what was cut; no runtime role writes it.
- Final: a trigger refuses every change to a terminated affiliation and any status change away from `closed`, whoever
  writes.
- Neither touches money directly: accrual (0073) stops at the termination time and nothing accrued before it is
  cancelled (OD-P5 open); no invoice effect exists. Both are on the post-restore re-apply list (`docs/backup-recovery.md`).

## Commission accrual (migration 0073, shadow, fail-closed)

The poster role `hyperchat_ledger` runs `agency_commission_post(donation)` / `agency_commission_post_pending(max)`,
sibling definers of the shared ledger's posters (0067, unchanged), under the same per-donation advisory lock. For a
donation the ledger has already recognized:

- **Rate:** `agency_commission_rate_at(affiliation, checkout time)` of the creator's one affiliation. None (or a
  checkout after termination) accrues nothing. Two affiliations with a rate are refused, never guessed.
- **Clamp (OD-P8-3 option a):** `min(agency rate, the creator fee snapshotted on the donation's gross_recognized row)`.
  A 0 % creator accrues nothing (L-AGENCY-1 option a).
- **Amount:** the ledger's own rounding rule (`ledger_rule_tds`, half away from zero) in minor units and INR paise,
  each capped at that donation's platform allocation, so the L2 check (commission within platform) holds.
- **Posting:** one `agency_commission_accrued` ledger entry (shadow, `agreement_id` = the affiliation, `rate_bp` = the
  applied rate) and one append-only `agency_commission_accruals` row (readonly SELECT only).
- **State, judged at posting time (OD-P4 open):** `on_hold` while the agency is suspended or closed, or the affiliation
  is not active. No affiliation is active until G7 (the identity check) exists, so every accrual is held today.
  Nothing releases a hold.
- **Refunds, disputes and reverts:** the commission follows the ledger step by step. For each ledger reversal step
  (one PAY-15 event), exactly once, a `component_reversal` on component `commission` brings the commission net of
  reversals to the rule replayed on what remains: `min(ledger_rule_tds(gross left, rate_bp), platform left)`, in minor
  units and INR paise. A revert is a negative step, and a zero step is still posted (the version is the watermark), so
  L2 holds at every step. A donation PAY-15 holds waits (`held`). A PAY-15 reversal the ledger has not mirrored yet
  waits (`reversal_pending`) and resolves on the next run.

Until the owner records cost inputs (0081) no rate can be set and nothing accrues; tests seed rates as the owner.

## Invoicing (migration 0074, fail-closed, nothing payable)

An agency submits a PDF service invoice against its eligible, unreserved commission once that balance reaches its
threshold; HyperChat reviews it. **No state is payable**: there is no `paid` state (the state CHECK excludes it), no
payment record and no payout instruction (OD-P7). `approved` is a reviewed claim only.

- **Balance**, per agency and currency (`agency_invoice_balance`, aggregates only, never a creator or donation):
  eligible = the net commission (accrual minus its commission reversals) of accruals that are `accrued` (never
  `on_hold`, OD-P4) **and** marked in `agency_commission_eligibility`; reserved = invoices `submitted`, `under_review`
  or `approved`; available = eligible - reserved.
- **Threshold**: `POST /api/v1/admin/agencies/{id}/invoice-thresholds` `{currency, minimum_minor, reason}` (step-up
  `agency.invoice_threshold.set`); append-only, the newest is in force. No threshold, no submission.
- **Submission** (portal): `POST /api/v1/agency/invoices/documents` `{size}` returns a presigned PUT into the private
  store's quarantine prefix (one PDF, at most 5 MB); `POST /api/v1/agency/invoices` with an `Idempotency-Key` header
  submits it. Under one per-agency lock the definer refuses `no_threshold`, `negative_balance`, `below_threshold` and
  `over_limit` (both with `maximum_eligible_minor`), a duplicate invoice number or document, and a reused key with a
  different body (`idempotency_conflict`); a replay answers the first result. A suspended or closed agency cannot
  submit. `GET /api/v1/agency/invoices` lists the balance and the agency's own invoices.
- **Review** (admin, step-up `agency.invoice.decide` on `agency-invoice:{id}` with `{action}`):
  `POST /api/v1/admin/agency-invoices/{id}/decision` `{action: review | approve | reject | invalidate, reason}`.
  `submitted -> under_review -> approved -> invalidated`; `submitted | under_review -> rejected`. Rejection and
  invalidation need a reason and release the reservation exactly once; a guard trigger allows only these transitions
  and never changes an invoice's amount, currency or document. `GET /api/v1/admin/agency-invoices?state=&limit=&offset=` lists them with the total;
  `GET /api/v1/admin/agency-invoices/negative-balances` lists agencies a reversal took below zero (computed on read, not a stored flag).
- **Documents**: a separate private store (`HYPERCHAT_INVOICE_STORE_BUCKET`, `..._ACCESS_KEY_ID`,
  `..._SECRET_ACCESS_KEY`; its own bucket, never the public media bucket, through the `ObjectStore` interface only).
  Unset: the document and submission routes answer 503. Uploads land in `agency-invoices-quarantine/`; only a
  validated document under `agency-invoices/` is ever served, as a 60-second presigned GET with
  `Content-Disposition: attachment`; a URL is never stored.

Placeholders for open decisions (each refuses, never guesses):

| Open decision | Shipped behaviour |
|---|---|
| Funds-control rule (02 §8; reconciler, OD-L2 holdback) | nothing writes `agency_commission_eligibility`: every balance is 0 |
| D2: PDF validation and malware scan (owner APPROVED 2026-12-05; migration 0077, not installed) | only the scanner (`docs/agency-invoice-scan.md`, off by default, nothing installed on a server) marks a document `clean` (or `rejected`, final), after it re-hashes the quarantined bytes (the upload URL stays valid up to 5 minutes) and the database checks its evidence; until it runs, no invoice reaches `under_review` and no document is served |
| Rejected-invoice corrections (PDP open item) | an invoice number and a document SHA-256 stay used after rejection or invalidation (UNIQUE per agency): a corrected invoice needs a new number and document |
| G7: agency identity and payment-detail verification | nothing writes `agency_payee_verifications`: approval is refused (`agency_unverified`) |
| D6 / OD-P5: termination and submitted invoices | `agency_close` (0070) is unchanged; a suspended or closed agency cannot submit; review of submitted invoices continues; a suspended agency's invoice is not approved |
| D7 / OD-L3: a reversal after a reservation | a negative balance refuses submission and is listed for review; nothing is invalidated automatically |
| OD-P7: partial payments (and payment itself) | not built: no `paid` state |

