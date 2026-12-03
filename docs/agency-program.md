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
