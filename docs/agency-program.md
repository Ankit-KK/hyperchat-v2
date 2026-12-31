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
  The worker sends them (migration 0112, `docs/email-architecture-proposal.md`, section 7): the form and the decision
  never wait for an email or fail because of one. A retry does not count as another form.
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
`agency_application_approve` and `agency_application_reject` (EXECUTE hyperchat_app only). Both, like every other
function here that takes an administrator's name, check for an administrator who is signed in (migration 0137,
`docs/admin-audit-log.md`) and lock the application, so concurrent decisions serialise; approval claims the step-up grant at its own write.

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
  Once revoked it takes no update at all, from any role (migration 0115); signing in again makes a new session.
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

### Real or test (migration 0108; OBS-2)

`POST /api/v1/admin/agencies/{id}/classification` `{classification: real|test, reason}` (step-up `agency.classify`
`{classification}`), in any status and both ways. The passkey is required in every enforcement state, `draft` included
(0082's rule): the route and the database both refuse without it. The history (`agency_classification_events`) is
append-only and keeps the administrator, the approval and the reason.

- An agency is **not classified** until an administrator marks it: no default, no backfill.
- The public figures (`/api/v1/metrics/*`) leave out the creators of every agency not marked `real`. A refused
  partnership excludes nobody; an ended one still does.
- Nothing else reads it: affiliations, commission, accruals, invoices, holds and payouts are the same for all. Only
  administrators see it, never the agency or its creators.

### Creators: real or test (migration 0110; Q-65)

`POST /api/v1/admin/creators/classification` `{creator_ids, classification: real|test, reason}` marks 1 to 100 creators
named one by one, all or none. The passkey (step-up `creator.classify`) is required in every enforcement state and fits
exactly that list and that value. `creator_classification_events` is append-only, one row per creator and change; the
newest row is the value. `GET /api/v1/admin/creators` shows it and filters by it (`classification=unclassified`).

- A creator is **not classified** until an administrator marks it, an automatically activated one too.
- The public figures count a creator only when it is marked `real` **and** every agency it belongs to is marked `real`.
  Neither mark sets the other. They use today's marks for all donations, also the old ones.
- Nothing else reads it: checkout, fees, the ledger, commission, KYC, activation and payouts are the same for all. Only
  administrators see it, never the creator, its linked accounts, its agency or the public.
- The mark follows the creator page: it stays when the owner changes.
- With no creator marked, all five public figures are 0. Not to be used before gate P-8 is passed.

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
  - Every accrual must have an affiliation proven active at checkout (`agency_affiliation_was_active`, proven from
    the activation record since 0104). Nothing can be activated today, so every lift is still refused in practice.
  - `affiliation_not_active` is lifted only by the basis `active_at_checkout` (no event or decision; the agency active
    or restricted): a donation checked out while the partnership was active but posted after its termination. That
    basis lifts nothing else, and it needs the same proof.
  - `agency_commission_held(agency)` lists what is still blocked and why.
- **Administrators' releases** (0113, owner 2026-12-15): `POST /api/v1/admin/agencies/{id}/held-commission/release`,
  always with a passkey. It lifts a hold and nothing else; invoices, verification and the funds rules still decide later.
  - Only commission held as `affiliation_not_active`, of a partnership that ended for another reason than `for_cause` or
    the agency's closure, and that was active at checkout. All or nothing, at most 500 donations in one currency.
  - Refused, and left to the owner: any for-cause hold, decided or not; a suspended or closed agency's holds; a donation
    with an open dispute, a pending refund or an accounting hold.
  - `agency_commission_releases` (append-only) names the administrator and the grant. A hold lift without a row there is
    the owner's. A wrong release is stopped by the owner's for-cause hold on the partnership.
  - The release and its operator alert (`agency_commission_released`, docs/alerting.md) are one transaction: both are
    recorded, or neither. Delivery to Discord comes later and never changes the release.
  - Active at checkout is read from the activation record (0104). A partnership that was never activated, or only after
    the checkout, is refused as `not_active_at_checkout`. While 0082 is off nothing activates, so nothing is released.
- **For the funds work:**
  - `agency_commission_block_reason(donation)`: NULL, or `unknown_accrual` | `for_cause_hold` | `withheld` |
    `agency_suspended` | `agency_closed` | `affiliation_not_active` | `donation_not_approved` (0123: the donation is pending or
    rejected, or its money is still in the held account). The invoice balance counts only NULL.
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

The KYC identity half (CR-07..CR-11 "plus verified KYC identity") is built fail-closed (migration 0104, "Agency
verification and affiliation activation" below): an affiliation becomes `active` only through
`agency_affiliation_activate`, which follows 0082's requirement exactly. In one transaction, as the schema owner, it
calls `kyc_identity_match_cases_open(<creator owner's user id>)` (the 0082 advisory lock, held to commit), reads
`agency_identity_verdict(signup)`, and activates only on `none`. On any other answer it refuses, writes nothing else and
**commits**, so the opened cases stay for the owner's review. If the administrator's session ends during the identity
check, it raises instead: nothing is written, and the route answers 403 (0137). 0082 ships disabled (`unavailable`), so nothing activates
today, and no agency ever sees the verdict or a case.

Admin: `GET /api/v1/admin/agency-affiliations?state=needs_admin_review|pending_identity|refused|all`, `GET .../{id}`
(with events), `POST .../{id}/resolve` `{decision: clear|refuse, note}`. Clearing needs step-up
`agency.affiliation.clear` on `agency-affiliation:{id}` with `{}` and moves it to `pending_identity`; refusing closes it.
A refusal is re-applied after a whole-database restore (docs/backup-recovery.md).

## The agency profile and contacts (migration 0119; PDP 2.0 section 4.2 "Organization settings")

An agency owner sees and edits only its own organisation. There is no directory and no public page: the profile is
private to the owner and to administrators.

| Route | Who | Effect |
|---|---|---|
| `GET /api/v1/agency/profile` | agency session | the owner's own profile: `organization` (name, country, status: read only), `website`, `social_links`, `description`, `contact` (`name`, `email`, `phone`), `logo` (a signed link or `null`) |
| `PATCH /api/v1/agency/profile` | agency session + CSRF | changes only the fields sent; answers the profile and `changed` (the field names that really changed) |
| `PUT /api/v1/agency/profile/logo` | agency session + CSRF | the request body is the image; sets or replaces the logo |
| `GET /api/v1/agency/profile/logo` | agency session | the owner's own logo as an image (404 without one) |
| `GET /api/v1/admin/agencies/{id}/logo` | admin | that agency's logo as an image (404 without one) |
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
  (never an object the new logo shares); a failed upload deletes what it created. When the database's
  answer is lost, the row is read again under the logo lock and only what it does not name is deleted (nothing, and a log
  line, if it cannot be read). Ten upload attempts per agency per day
  (refused ones included). Without the media store: 503.
- **Showing the logo:** the two `logo` reads answer the stored WebP itself (`image/webp`, `nosniff`, `private, no-store`, no `ETag`), because
  the portal's and the admin's security policy loads no picture from the storage address. The object's key comes from the
  agency's stored profile, never from the request, and must be under that agency's own prefix. At most 5 MB; 60 reads a
  minute per agency and per administrator (429). Each API process reads two logos from the storage at a time, for both
  routes together; while both reads run, the next one is answered 503 at once, whichever agency it is for (try again
  shortly). A logo that cannot be read: 503. Every answer of the two routes, refusals included, carries
  `Cross-Origin-Resource-Policy: same-origin`: the logo is for the portal's and the admin's own pages, which read it with
  a CORS request.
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

## The creator roster (11.12; read only, no migration)

`GET /api/v1/agency/creators?limit=&offset=` (agency session, agency origin, access `full`; a restricted agency gets
403 `agency_restricted`) lists the agency's **own** partnerships, newest first, with `total`:

| Field | Meaning |
|---|---|
| `invitation_id` | the invitation that created the partnership: the handle for a termination request |
| `display_name` | the creator's own display name once it has a creator page, else the name on its application; `null` while the row is in review or refused |
| `onboarding` | `applied` (waiting for HyperChat's review), `declined`, `onboarding` (approved, not live yet), `active`, `inactive`; `null` while in review or refused |
| `partnership` | `pending` (both review stages and the identity check), `active`, `closed` (a refusal) or `terminated`: the words of the invitation list and the dashboard |
| `joined_at`, `ended_at` | when the creator accepted the agreement, and when an administrator ended the partnership |

Never in it (CR-02, CR-07..CR-11, CR-20): a donation or any money figure, a KYC detail, a reason for a refusal or an end, a
match result, another agency's creator, and **no existing creator's identity**: a partnership waiting for an
administrator's review (an ambiguous match) or refused (an exact match) shows no name and no onboarding state. No-store.

## The agency's agreements (11.13; read only, no migration)

`GET /api/v1/agency/agreements?limit=&offset=` (agency session, access `full`; a restricted agency gets 403) lists the
agency's **own** agreements, newest first, with `total`. Each row, keyed by `invitation_id` as in the roster:

- `display_name`, `partnership` (`pending`, `active`, `terminated`) and `ended_at`, as in the roster;
- `agreement`: what the creator accepted when it joined: `version`, `sha256` (of the exact text shown) and `accepted_at`.
  The text is the document at that version and hash; the database stores the two, not the text;
- `rate`: `current_bp`, the approved commission rate in force now in basis points (`null` when none has started, and
  `null` from the moment the partnership ends: 0070), and `schedule`: every approved rate with its `effective_from`
  (history and future starts; rates are prospective and never edited).

A partnership waiting for an administrator's review or refused is **not listed** (it never carried an agreement, and a row
would say something about another person). Never in it: a margin, cost, the ceiling, a loss approval, the administrator
or their reason (admin only), nor any donation or commission amount (CR-20). No-store.

## The creator's view

`GET /api/v1/dashboard/streamers/{streamer}/agency` (the creator's owner, a linked account or an administrator, as every
creator route) returns that creator's own partnership, or `null` when it did not join through an agency:

- `agency_name`;
- `status`: `pending`, `active`, `closed` (refused) or `terminated`. Review stages are one `pending`, as for the agency;
- `accepted_at`: when the creator accepted the partnership agreement;
- `terminated_at`: when an administrator ended the partnership.

It never shows a commission figure, the cause of a refusal or termination, a match result, another creator or anything
about the agency beyond its name. It is read only; asking to end the partnership is a separate route (below).

## Termination requests (migration 0120; PDP v2.0 section 3.4)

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
  `submitted -> under_review -> approved -> invalidated`; `submitted | under_review -> rejected`. An invoice that ever
  had a payment record is never invalidated (below). Rejection and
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
| G7: agency identity and payment-detail verification | built (0104); no country is enabled (0103), so nothing can be verified and approval is refused (`agency_unverified`) |
| D6 / OD-P5: termination and submitted invoices | `agency_close` (0070) is unchanged; a suspended or closed agency cannot submit; review of submitted invoices continues; a suspended agency's invoice is not approved |
| D7 / OD-L3: a reversal after a reservation | a negative balance refuses submission and is listed for review; nothing is invalidated automatically |
| OD-P7: partial payments (and payment itself) | built fail-closed (0106): full payment records only, never partial; switched off |


## International agencies (migration 0103, fail-closed: no country enabled)

PDP v2.0: global applications and dashboards from launch; agency payouts are enabled **country by country** after
verification; money is never INR-assumed.

- `agency_currency_precision`: the currencies agency money may use and their minor-unit digits, seeded with the
  two-decimal currencies V2 already handles (INR, USD, EUR, GBP, AED, AUD, CAD, PHP). A threshold or an invoice in any
  other currency is refused (`unknown_currency`, 422; a trigger on both tables backs the route). The database owner
  adds a currency (append-only).
- `agency_payout_countries`: per country, whether agency payouts are enabled, in which currencies, which verification
  fields that country requires, and the evidence for the decision (corridor, bank route, KYB, tax counsel). The newest
  row is in force; **no row means disabled**, and none ships. Owner-only, append-only.
- `agency_payout_availability(agency)`: shown on the portal dashboard and the admin agency view as
  `payouts: {available, reason, currencies}`; `country_not_enabled` is the "payments not yet available in your country"
  state. Evidence and required fields are never returned.
- An agency in a country without payouts may still submit invoices (coordinator 2026-12-06); they are reviewed, never
  paid.

Evidence needed before a country row is written (G2 / tax): the per-country corridor and bank route, KYB rules,
withholding / tax treatment, the invoicing currency and who bears FX, and tax counsel's sign-off.


## Agency verification and affiliation activation (G7, migration 0104, fail-closed)

**Verification** (PDP v2.0 §3.3 step 6). `agency_payee_verifications` is an append-only event log, `verified` or
`revoked`; the newest event decides, and only for the agency's current country (`agency_verified`). Payment details
are stored **masked only**: payout method (`bank_transfer` | `wire`), the last four characters of the account, the bank
code (IFSC / SWIFT) and a bank-portal beneficiary reference. Any other field (a full account number included) refuses
the call.

`POST /api/v1/admin/agencies/{id}/verification` `{action: verify|revoke, fields, evidence, reason}` (201; step-up
`agency.verification.record` on `agency:{id}`, **required in `draft` too**, migration 0133). The approval of a
`verify` covers exactly what is stored: the action, the agency's country, the ten payee fields, the reason, and
`evidence_sha256` (the SHA-256 of the evidence's canonical JSON; the evidence itself is not in the signed text, which
`stepup_challenges` keeps). The database reads these back from the row it stored, so any other value, agency or
administrator is refused and nothing stays written. The function refuses to run at any isolation level but the default
(READ COMMITTED), where what it reads after its locks is current. A `revoke` is approved in the same way for `{action, reason, evidence_sha256, verification_id}`:
the last one is the verification it ends, so an approval never carries over to one recorded since. Field values, the reason and
the evidence take no control characters; evidence keys are `[a-z0-9_]` and its numbers whole.
**No long numbers.** A legal name, organisation type, address, beneficiary reference, reason or evidence with 9 digits in a
row, or three groups of 3 to 6 digits with one space or hyphen between them, is a `bad_request` (a SHA-256 is no number). The
API answers so before it asks for a passkey, the database again. It is a check for typing mistakes.
`tax_id` and `registration_id` may be long: the page only asks to check them.
A `verify` of an agency that was verified before, revoked since or not, writes the operator alert `agency_payee_changed`
(docs/alerting.md) in the same transaction: ids and the names of the changed fields, never a value.
`verify` needs an agency that is active or
`restricted` (0080: closed not for cause, so it may still invoice what it earned, OD-P5; suspended and closed for cause
are refused) whose country is enabled (0103), every field the country row requires (`required_fields`: `{field: true}` or `{field: [allowed]}`) and
non-empty evidence. `revoke` needs a current verification and a reason; approval (and payment) stop at once.
`GET .../verification` returns `{verified, events, payouts}`. Refusals: `country_not_enabled`, `agency_inactive`,
`missing_required_field`, `country_misconfigured`, `not_verified`, `reason_required`, `bad_request` (422 / 409 / 404).
A revocation is re-applied after a whole-database restore (docs/backup-recovery.md). Invoice approval asks
`agency_verified`; the payout availability reason gains `unverified` (between `country_not_enabled` and `ok`). A
revocation takes the agencies row and then 0074's per-agency lock, the one invoice approval holds while it reads
`agency_verified`, so an approval never slips past a revocation.

**Activation** (CR-07..CR-11). `POST /api/v1/admin/agency-affiliations/{id}/activate` (step-up
`agency.affiliation.activate` on `agency-affiliation:{id}` with `{action: activate}`) moves `pending_identity` to
`active` when: the agency is active; the application is approved and its creator active; the creator's current KYC is
approved with no open payout hold; and 0082's cross-creator identity verdict is `none`. In the same transaction it
first opens any missing identity case (`kyc_identity_match_cases_open`, whose lock is held to commit), then reads
`agency_identity_verdict(signup)`. Any other verdict is refused with 409 (`identity_check_unavailable`,
`identity_ambiguous`, `identity_match`) and **committed** (a committed refusal also spends the step-up approval), so the opened cases stay for the owner's review, while
nothing else is written: a match is held for manual review and changes no account, application or partnership (owner
2026-12-08). Such a partnership stays `pending_identity`; `POST .../resolve` takes only `needs_admin_review`, so the
explicit way to end it is `POST /api/v1/admin/agency-affiliations/{id}/terminate` (no other route exists for it). 0082 ships disabled (`unavailable`), so **nothing activates today**. There is no manual override, and no
agency route shows a verdict or a case. Only `terminated` follows `active`; the activation record never changes.

`activated_at` is `clock_timestamp()` taken after every lock, so an activation that waited is never dated before it was
checked.

**Lock order** (every writer here): the agencies row, then 0074's per-agency advisory lock (0080's order for
payability writers), then the affiliation row, then 0082's identity lock. 0082's record and resolve take only the
identity lock, and the invoice definers only the agency locks, so no two writers wait on each other in a cycle.

`agency_affiliation_was_active(affiliation, at)` (0080's G7 seam) is redrawn: `activated_at <= at` and not terminated
by then. Every 0080 hold lift checks it per item; with it, `active_at_checkout` lifts an `affiliation_not_active` hold
on a donation checked out while the partnership was active but posted after its termination, and never one checked
out before the activation. An active partnership takes new prospective rates (0081).

No retroactive commission (PDP §3.2 item 7): accruals held before activation are never released by it; the
eligibility writer counts only donations at or after `activated_at`.


## Funds-control eligibility writer (G2, migration 0105, fail-closed)

An accrual counts toward the agency's invoice balance only once `agency_commission_eligibility` holds its row. The
writer `agency_commission_eligibility_post(donation)` (and the paged `agency_commission_eligibility_post_pending(max,
after)`, run page by page by
`python -m app.agency.eligibility --max N` as `hyperchat_ledger_poster` from the ledger poster's unit) writes it when **all**
hold, otherwise it returns the first reason and writes nothing:

| Condition | Reason when not |
|---|---|
| the `eligibility` switch record is on (`agency_finance_switches`, owner-only, append-only; no row = off) | `disabled` |
| an accrual exists | `no_accrual` |
| 0080 blocks nothing (`agency_commission_block_reason` is NULL: no unlifted hold, no for-cause hold, no withheld decision) | `blocked:<reason>` |
| the agency's funds are not held (`agency_funds_hold` is NULL; OD-P4: a suspension holds eligibility) | `funds_held:<hold>` |
| the partnership was active at the donation's checkout (`agency_affiliation_was_active`), for every accrual, `accrued` ones included: 0073 judges it at posting, so a checkout before the activation posted after it is stored `accrued` with no hold | `not_active_at_checkout` |
| the agency is verified (0104) | `agency_unverified` |
| the ledger recognized it; no PAY-15 hold, open dispute or unmirrored reversal (ledger or commission) | `not_recognized`, `held`, `disputed`, `reversal_pending`, `commission_reversal_pending` |
| the 0075 payout rule in force is payable and its holdback has passed | `no_rule`, `not_payable`, `holdback` |
| bank-reconciled funds-control evidence exists (`agency_funds_control_evidence`, a seam returning NULL until W9) | `funds_unconfirmed` |

The row's evidence records the settlement evidence, the payout rule, the holdback end, the verification event and the
activation time. `HYPERCHAT_AGENCY_ELIGIBILITY_ENABLED` is false by default (the CLI then exits 0 without connecting).
Locks, in this order: the agencies row FOR SHARE (it waits for a suspension or closure, never for 0073's accrual
insert, whose foreign key takes FOR KEY SHARE there), 0074's per-agency lock (an eligibility row moves the balance),
then the ledger poster's per-donation lock, only tried: when it is held the result is `busy`, nothing is written and the
next pass retries. A page visits at most `max` accruals (one transaction) and returns the last id visited, so locks stay
bounded and a permanently ineligible accrual never starves a later one. The payout rule and the holdback are read with
`clock_timestamp()` after the locks. `busy` joins the reasons. Only `hyperchat_ledger_poster` (0087) may
run the pending walker; no role may run the single-donation writer. It writes records only; no code path sends money.

Evidence needed before anything is eligible: W9 settlement ingestion (Razorpay settlement id + UTR reconciled to bank
credits; Stripe transfers) re-rendering the seam, and the owner's decision record turning the switch on.

## Agency payment records and `paid` (Partner item 12, migration 0106, fail-closed)

A payment record writes down what an administrator paid **by hand**. It moves no money, calls no provider, and no code
path here sends money. Paying any agency still needs the owner's separate approval.

**Closed until its safeguards are installed (0123).** `agency_payment_safeguards_missing()` names what is still required:
`payee_verification_bound`, `voided_payment_kept` (0138), `payment_evidence`, `check_before_transfer` and
`refund_dispute_reconciliation` (0146). While the list is not empty the database refuses (SQLSTATE `HC123`) to turn the
`payments` switch on and to record a payment or a correction. Turning the switch off and the `eligibility` switch stay
possible. A void needs the `payments` switch (0138), so while the list has an entry and the switch is off, no record can be
voided either. The payment and correction routes then answer 409 `safeguards_missing`; nothing is written and the step-up
grant stays unspent. Only the migration that brings a safeguard takes out its entry. An empty list does not authorize a payment.
The upgrade to 0123 stops while the switch is on.
`payee_verification_bound` is absent only while 0133 is installed and every verification that counts today was approved with a
passkey for exactly its row. If it is in the list, verify the agency concerned again or revoke its verification.
`voided_payment_kept` is absent only while 0138's four functions have exactly its texts and the triggers behind them are on.

- `POST /api/v1/admin/agency-invoices/{id}/payment` `{paid_on, transferred_at, method, reference, documents, note?,
  payout_line_ref?}` (201; step-up `agency.invoice.pay` on `agency-invoice:{id}` with `{method, reference, paid_on,
  transferred_at, documents}`) moves `approved` to `paid` for the
  invoice's **full** amount and currency (OD-P7: never partial).
  - The route answers 503 while `HYPERCHAT_AGENCY_PAYMENTS_ENABLED` is false (the default). The database refuses on
    its own while its `payments` switch record (0105) is off.
  - It refuses (409 unless noted) when:
    - the payments switch is off (`payments_disabled`);
    - the invoice is not approved (`invalid_state`);
    - a reported transfer of this invoice is open or says something else (`transfer_reported`, `report_differs`,
      `reference_conflict`, `already_paid`, `invoice_not_approved`; next section);
    - the reference was recorded before: held by a live payment of any invoice, in any method (`reference_in_use`:
      one transfer pays one invoice) or recorded for ANOTHER invoice, voided or not (`reference_other_invoice`).
      References are compared case-insensitively and stored as typed;
    - the invoice has a voided payment (`correction_required`): its next record is a correction, below;
    - a field is invalid (400 `bad_request`): `paid_on` is in the future or before the invoice date, or the method is
      unknown.
  - A hold, a closed or unverified agency, a country or currency that is not enabled and a negative balance no longer
    refuse the record: the transfer has happened. They are written into its exception (next section), and they still keep
    the invoice out of `agency_invoices_payable` and refuse a clearance (9144, owner 2026-12-30).
  - A `restricted` agency (closed not for cause) may be paid (OD-P5, owner 2026-12-05).
- `POST .../payment/void` `{reason}` (step-up `agency.invoice.payment.void` on `agency-invoice:{id}` with
  `{action: void}`) moves `paid` back to `approved`. It needs the payments switch, as the payment does
  (`payments_disabled`; migration 0138).
  - The payment row stays; a sibling void record marks it. Voiding does not reverse the bank transfer, and the
    record and its void are never changed.
  - After a void the invoice's next payment record is a correction (below), never a plain record: every replacement
    is linked to the voided one and carries a reason. That also covers a transfer the bank returned and a second real
    one (the reason says so).
  - **A void does not say that the money came back** (0138, owner 2026-12-23). The invoice's amount therefore stays
    reserved for good: the invoice cannot be invalidated (`payment_recorded`; the table's guard refuses the owner too)
    and `agency_invoices_payable` no longer lists it. No passkey or administrator overrides this. Money that really came
    back needs stored evidence and its own approval, which do not exist yet (tracker SR-A2-1b).
  - A void is re-applied after a whole-database restore (docs/backup-recovery.md).
- The admin invoice list gives each invoice `voided_payment` (`id`, `reference`, `method`, `paid_on`) or null: the
  voided payment no later record corrected, whose `id` a correction names. The agency list does not have it.
- `POST .../payment/correct` `{corrects_payment_id, correction_reason, paid_on, transferred_at, method, reference,
  documents, note?}` (201; step-up `agency.invoice.payment.correct` on `agency-invoice:{id}` with `{method, reference,
  paid_on, transferred_at, documents, corrects}`, so a plain payment grant cannot be used) records a NEW payment that replaces the newest voided payment of the same invoice. It carries
  either that payment's own reference (a wrong date: the bank transfer was never reversed, so its reference stays
  usable) or a reference never recorded before (a mistyped reference). A reason is required. It never initiates a bank
  transfer.
  - The same checks as a payment, then: the corrected record belongs to this invoice (404 `correction_target_invalid`),
    is voided (`correction_target_live`), has no replacement yet (`already_corrected`) and is the newest such record
    (`correction_not_latest`, so the chain never forks); the reference is not held live (`reference_in_use`) and was
    never recorded for another invoice (`reference_other_invoice`).
  - The corrected record and its void are never changed. The replacement links to them (`corrects_payment_id`), at
    most one per voided record: a further correction replaces the replacement once it is voided.
  - **One live payment per reference, one invoice per reference**, as database invariants for every writer (the claim
    table `agency_invoice_payment_references`, derived from the payments and voids): a reference ever recorded for
    another invoice stays refused there, even voided. A reference typed on the wrong invoice by mistake therefore has
    no path to the right invoice: this is an open owner question (Q-93 follow-up), not a decision.
- The guard allows `approved -> paid` only with a live payment record, and `paid -> approved` only once that record is
  voided. `paid` is otherwise final.
- `agency_invoice_balance` gains `paid_minor`: `available = eligible - reserved - paid`.
- The portal and admin invoice lists show a paid invoice's `payment` (`paid_on`, `method`, `reference`).
- `agency_invoices_payable(as_of)` is read-only. Only `hyperchat_ledger` (NOLOGIN) may run it and nothing calls it.
  - It lists approved invoices that never had a payment record, where: the payments switch is on, there is no funds
    hold, the portal is `full` or `restricted`, the agency is verified, the country and currency are enabled, the
    balance is `>= 0`, and no clearance, reported transfer or reference conflict of the invoice is open (9144, below).
- Agency payments are never combined with creator payout batches: no code here reads or writes the payout batch or
  export tables (0090, 0097). `payout_line_ref` is optional free text that nothing reads.
- Locks, in 0080's order: the agencies row FOR SHARE, then 0074's per-agency lock, then the invoice row, then a lock
  on the upper-cased reference (record, correction and void alike), so two agencies never record the same reference at
  once; the claim table keeps the rule for any writer that does not take the lock.
- A payment recorded after a backup is lost in a restore and must be recorded again as the first action after the
  restore (the payment switches on only for that), before any agency payment or payout batch
  (docs/backup-recovery.md).

## The owner's clearance before an agency transfer (migration 9144, draft)

Owner decisions of 2026-12-30. Nothing here moves money. Agency payments stay closed; `check_before_transfer` stays in the
list of missing safeguards.

- **Clearance.** `POST /api/v1/admin/agency-invoices/{id}/clearance` (201), only the recorded owner account, with a passkey
  in every state. It lets one transfer of this invoice, amount and verified bank details leave within 24 hours. It ends at
  once when the bank details or the recorded owner change, also if the old values return. 503 while
  `HYPERCHAT_AGENCY_PAYMENTS_ENABLED` is false.
- **The last look.** `GET` on the same path, right before the click at the bank: `result` is `ok` only while the whole
  present minute lies inside a clearance. In its first minute the answer is `wait`: wait for the next full minute before you
  make the transfer. Once a payment has been recorded for the invoice, also one voided since, the answer is
  `payment_recorded`: a void does not say that the money came back.
- **Release.** `POST .../clearance/release` answers 409 `waiting_time_not_set` until the owner has set how far the bank
  statement must reach past the end. An ended clearance blocks a new one until then.
- **Every record of a transfer** (payment, correction, report) names `paid_on` (the Indian day), `transferred_at` (seconds
  since 1970, a whole minute, cut off and never rounded; null when the bank shows only the day) and `documents` (1 to 20 of
  `{kind, sha256, name}`; the files stay with the owner).
- **Authorized** has three values, set by the database when the record is made and never changed: `shown` (the transfer's
  minute lies wholly inside a clearance, no other transfer of the invoice is recorded or reported, and the record was made
  with a passkey), `not_shown` (the evidence cannot show it) and `none`. Only `shown` counts as authorized. The time is what
  the administrator read in the bank's evidence.
- **Exceptions.** A payment that is not `shown`, or that failed a check, is recorded together with an exception that names
  what failed. Every agency payment, every void and every exception raises an alert in the same transaction
  (docs/alerting.md).
- **Reports.** `POST .../transfer-report` `{currency, amount_minor, paid_on, transferred_at, reference, reason, documents,
  corrects?}` (201) writes down a transfer that is not a payment yet, or that must not become one: a second transfer for a
  paid invoice, one for an invoice that is not approved, a reference also reported elsewhere. Any administrator with a
  passkey, also while agency payments are closed. It changes no paid amount. Another amount or currency than the invoice's
  is refused (`amount_differs`) until the owner has decided how to record it.
  - A reported transfer keeps its invoice from being cleared, invalidated or paid with another reference. One reference on
    two invoices blocks both until the owner has decided.
  - `corrects` (the report's id, a random UUID) replaces the newest report; the old one stays. A correction lifts no block
    and never improves the value. The same holds when a reference comes back that the owner decided was not this invoice's.
- **Decisions.** `GET /api/v1/admin/agency-transfer-exceptions` lists every exception, undecided ones first: at most
  1000, and `more: true` says that the list was cut.
  `POST /api/v1/admin/agency-transfer-exceptions/{id}/resolution` `{outcome: confirmed | not_this_invoice, reason,
  documents}` (201), only the recorded owner with a passkey. "Not authorized" stays visible either way.
  - `not_this_invoice` says only that the reported transfer was another one's. If the invoice has a clearance, that stays
    open and keeps blocking: the cleared transfer may still be on its way. Without a clearance the invoice is free again.
- The worker writes each end of a clearance once an hour (`agency_clearance_ends_note`). The end itself does not wait for it.
