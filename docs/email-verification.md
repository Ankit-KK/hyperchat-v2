# Email verification (migration 0051, owner decisions 2026-11-29)

New accounts and new creator applications prove their email address before anything important happens. Links work
once, expire after **1 hour** (as password-reset links do) and are replaced by a newer link. Only the sha256 of a link
token is stored. Emails go through the existing mailer and templates (`verify-email` = authentication,
`confirm-application` = onboarding; the DEV allow-list applies). Links point at the frontend
(`HYPERCHAT_AUTH_LINK_URL`, the same host as reset links). Logs never contain an address, token or link.

## Creator applications

- `POST /api/v1/public/signups` stays anonymous. A new application is stored **unconfirmed** and the applicant gets a
  confirmation link (sent after the response, at most 3 per address per hour, keyed on the #200 email fold).
- An unconfirmed application is not in the admin queue (a 404 for every admin route, as if it did not exist), and
  the auto-invite loop (Stage 2A) never picks it up. The database refuses any review of it:
  `user_signups_reviewed_only_when_confirmed` allows only `submitted` until `email_confirmed_at` is set. So neither
  an admin, the loop nor `onboarding_issue_invite` (0038), which all need an approved application, can reach one.
- Submitting again with an unconfirmed address sends a new link (the first submission's fields are kept). Submitting
  with an address that already has a confirmed application changes nothing and sends nothing. The answer is always
  `201 {"status": "received"}`.
- Unconfirmed applications are deleted by the daily cleanup **7 days** after they were submitted.
- Applications that existed before 0051, and those the legacy ETL imports, count as confirmed (as of their
  `created_at`). Any direct SQL insert defaults to confirmed; the form is the only writer that stores NULL.

## Accounts

- `users.email_verified_at` is the proof; `users.email_verified_via` says how: `link`, `google`, `invite`,
  `password_reset` or `bootstrap` (NULL for accounts verified before 0051). An earlier proof is never overwritten.
- **Proven-email paths** verify at once:
  - Google sign-in, when the verified Google address is the account's address;
  - accepting an admin, staff or application invite (the token went to that inbox);
  - completing a password reset (same proof);
  - `bootstrap-admin`.
- An admin email correction (D11) clears the proof and burns every open link (a link to the old address never
  verifies the new one).
- **Imported (legacy) accounts, owner "Verify on first sign-in":** the ETL loads every account unverified. An
  imported, unverified, non-admin account's first email+password sign-in with the **right** password opens no
  session: it sends a verification link and answers `403 {"error": "Check your email: ...", "code":
  "email_verification_sent"}`. A wrong password gets the usual generic 401 and sends nothing. After the link is
  opened, the next sign-in proceeds. Google sign-in with the same address also verifies it. Administrators are not
  affected. At most 3 links per account per hour; past that the answer is the same but nothing is sent.
- Accounts created in V2 are created through proven paths (invites, bootstrap), so they start verified. There is no
  self-registration today; when it exists, its accounts start unverified.

## API contract (for the frontend)

| Route | Body | Answers |
|---|---|---|
| `POST /api/v1/public/signups` | the form, unchanged | `201 {"status": "received"}` |
| `POST /api/v1/public/signups/confirm` | `{"token"}` | `200 {"status": "confirmed"}`; `400 {"error", "code": "email_not_verified"}` for an unknown, used, replaced or expired link |
| `POST /api/v1/public/signups/resend` | `{"email"}` | `202 {"status": "received"}`, always |
| `POST /api/v1/auth/login` | unchanged | as before; plus `403 {"error", "code": "email_verification_sent"}` for an imported, unverified account with the right password |
| `POST /api/v1/auth/email/verify` | `{"token"}` | `200 {"status": "verified", "message"}`; `400 {"error", "code": "email_not_verified"}` |
| `POST /api/v1/auth/email/resend` | `{"email"}` | `202 {"message"}`, always |

The links the emails carry, for the frontend to route:

- `<HYPERCHAT_AUTH_LINK_URL>/confirm-application?token=<64 hex>` → `POST /api/v1/public/signups/confirm`
- `<HYPERCHAT_AUTH_LINK_URL>/verify-email?token=<64 hex>` → `POST /api/v1/auth/email/verify`

The public routes need a donor-tier Origin, as the form does. Rate limits per client address per hour: form 5,
confirm 20, resend 10 (applications); verify 20, resend 10 (accounts).

## Audit events

`signup_confirmation_sent`, `signup_confirmed`, `signup_confirmation_expired` (with the application id);
`email_verification_sent`, `email_verified` (reason `link` or `google`), `email_verification_expired` (with the
user id); `*_not_sent` and `*_failed` for a rate limit or a mail failure. No address, token or link.
