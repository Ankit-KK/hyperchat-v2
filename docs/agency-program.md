# Partner Program (agencies)

The Partner Program lets agencies, esports organisations, talent managers and creator networks bring **new** creators
to HyperChat (PDP v2.1, owner-approved; binding decisions CR-07..CR-11). It is not the ClipWave partner API
(`/api/v1/partner/*`, `docs/partner-api.md`): that keeps its name, routes, `x-api-key` keys and tables, and nothing in
the agency programme accepts a ClipWave key.

Status: **G01 (applications and approval)** is built. Agency accounts and sign-in, invitations and affiliations follow
in their own migrations. No commission, accrual, invoice or payout exists (owner, 2026-12-02).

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
- The form creates no account, no agency and sends no email.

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

Isolation rules (tested in `backend/tests/agency/test_agency_portal_db.py`):

- An agency route answers only an agency session; a request carrying an Origin must carry the agency tier's.
- CORS: `/api/v1/agency/*` is credentialed for the agency tier only; the agency tier is credentialed nowhere else.
- A ClipWave `x-api-key` is meaningless on every agency route; an agency session is meaningless on `/api/v1/partner/*`,
  the creator dashboard and the admin routes; a main session token under the agency cookie's name, or the reverse,
  resolves nothing.
- Database: no runtime role inserts an account (only `agency_owner_invite_accept`, EXECUTE `hyperchat_auth`); only
  `hyperchat_auth` can read a password hash or token hash; a session can only slide while live or be revoked once.
- A closed agency's or inactive account's sessions stop resolving immediately.

Not built yet: agency password reset (an admin can re-issue nothing once the owner exists), suspension and closure
routes, a second agency user.
