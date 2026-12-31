# Administrator step-up authentication (passkeys): S1, S2 and S3

S1 is the foundation of administrator MFA (approved design: WebAuthn only, a separate verifier, operator-approved
passkeys, single-use action-bound grants). S2 connects the API to it (endpoints, action-bound grants on the sensitive
admin routes, no Google auto-linking for administrators). S3 (migration 0027) makes PostgreSQL itself require the
grant on every sensitive administrator write, whatever code issues it.

**Status:**
- **Code ready** (S3 merged): the guards exist and are tested; nothing changes for a caller without a grant while
  the state is `draft`.
- **Deployed on DEV, inert:** DEV's database carries the step-up migrations (0025 to 0028, 0037 and 0095), and its
  state is `draft`. The verifier is **not installed** there, so the passkey endpoints answer 503 and no passkey is
  enrolled. Production does not have these migrations. The release and migration head of each environment change
  with every deploy, so they are in the deploy record, not here.
- **Not activated:** the enforcement state is `draft` everywhere. Activation is a separate, explicitly approved
  operator step (see "S3: activation prerequisites"); its audited command (P4, migration 0095) is described under
  "P4: audited activation", and running it needs its own owner go.

## The trust boundary

```
browser (frontend origin) ──▶ API  (OS user hyperchat; roles app / auth / lifecycle / worker)
   passkey signs SHA-256(canonical action)      │ Unix socket /run/hyperchat-stepup.sock
                                                │ (systemd: hyperchat-stepup:hyperchat 0660)
                                                ▼
                              step-up verifier  (OS user hyperchat-stepup; role hyperchat_stepup; no network)
                                                │ writes, only after verifying a signature itself:
                                                ▼ challenges · pending passkeys · grants · session assurance · events
                              PostgreSQL guards (migration 0025) repeat the checks for every role
```

- **A separate identity at every layer.**
  - The verifier runs as `hyperchat-stepup` from its own root-owned release tree (`/opt/hyperchat-stepup`).
  - Its environment file holds **no secrets**. It refuses to start if any other `HYPERCHAT_*` variable is present, so a copied `api.env` can't run it.
  - It has no network: `PrivateNetwork=yes`, AF_UNIX only.
  - Its database role is reachable only from its own OS user through `pg_ident`. No API user maps to it, not even root.
- **The socket.** systemd creates it as `hyperchat-stepup:hyperchat 0660`: the API's user can call it, and nobody else except root.
- **What the API can do.** It forwards ids and the browser's WebAuthn response. It **cannot** produce a grant, session assurance or an active passkey. Those exist only when the verifier verified a signature from an active passkey of that administrator, over the canonical action stored for that challenge.
- **What the database enforces itself (0025)**, whatever the caller:
  - a passkey is inserted `pending`; only the operator (`hyperchat_owner`) approves or revokes it
  - a passkey's identity never changes, and its sign count never decreases
  - a challenge is SHA-256 over its canonical action, and the database recomputes that hash
  - a challenge names its own administrator, session, action, target, parameter hash and expiry; it lasts at most 5 minutes and is used once
  - a grant needs an action challenge verified **in the same transaction**, with identical bindings and an active passkey; it lasts at most 2 minutes, is consumed once through `stepup_consume()`, and is claimed once, by one anchor write, in that same transaction (see "One grant, one action")
  - session assurance needs a session ceremony in the same transaction, for that administrator's own live session; it lasts at most 12 hours
  - the audit history is append-only for everyone, the owner included
  - enforcement can become `active` only through the operator, and only while every active administrator has at least two active passkeys
  - 0007's default privileges (runtime DML on every new table) are revoked on every step-up table

### What each compromised identity can and cannot do (tested in `tests/stepup/test_stepup_db.py`)

| Identity | Cannot | Still can |
|---|---|---|
| `hyperchat_app`, `hyperchat_auth`, `hyperchat_lifecycle`, `hyperchat_worker` (a SQL injection, a leaked connection, **or the whole API process**) | create, approve or alter passkeys (not even read their keys); forge a grant or session assurance; change the enforcement state; alter, delete or forge audit events; clear the verifier's rate limits; `SET ROLE` to the verifier or owner; call operator functions | read the enforcement state; `stepup_consume()` a grant it was **given** (only with exact bindings, once); ask the verifier for a ceremony (the administrator's authenticator must still sign it); deny service |
| `hyperchat_stepup` (the verifier process itself) | approve or revoke a passkey; insert one already active; use a pending or revoked passkey; change enforcement; alter or delete audit events; issue a grant without a challenge verified in the same transaction | issue grants and assurance for signatures it checks. **The verifier is trusted to verify signatures correctly.** That's why it is a separate, small, network-less service. |
| The operator (`hyperchat_owner` via the migrator, root on the server) | rewrite the audit history; activate enforcement while an administrator has fewer than two active passkeys | approve, revoke, recover |
| root on the server | — | everything (out of scope; host hardening) |

**Honest limits of S1.**
- The frontend origin is part of the trusted base. A script injected there could show a misleading action, so S2 and the frontend phase need a strict CSP and a separate admin origin.
- A compromised API process can still read whatever its roles read, act as any non-admin user, and use the third-party keys in `api.env`.
- Nothing is enforced until the operator activates it (S3 provides the database guards).

## One grant, one action (the interface S3 enforces)

A grant is consumed by the API and **claimed** by the database write that *is* the action. Both happen in the same
transaction, and both bind the administrator, the session, the action, the target and the exact parameter hash.

| Step | Who | Function | Rule |
|---|---|---|---|
| Consume | The API's transaction | `stepup_consume(grant, admin, session, action, target, params_hash)` | Exact bindings; once; unexpired; the administrator, passkey and session are still valid. |
| Claim | S3's guard on the action's **anchor** write (owner-only, SECURITY DEFINER) | `stepup_claim(admin, session, action, target, params_hash, anchor)` | Takes **one** grant consumed **in this transaction** with exactly these bindings that nothing has claimed yet. Otherwise it refuses. |
| Effect | S3's guards on the action's secondary writes | `stepup_effect(admin, session, action, target, params_hash, effect)` | Needs a grant **claimed** in this transaction with the same bindings. Records each named effect **once per grant** (`stepup_grant_effects`). |

**The policy.**
- **One approved logical action** has exactly one anchor write (e.g. the creator's status change for `creator.activate`). Its legitimate multi-table consequences are **effects** of that one claimed grant: the status event row, a revoked grace grant, an audit row. Each named effect happens once per grant, and only for the same administrator, session, action, target and parameters.
- **A second, independent sensitive action needs its own grant**:
  - the same action again (a second anchor write in the same transaction)
  - another action or another target
  - other parameters
  - a write attributed to another session

  In every case `stepup_claim` finds no unclaimed matching grant and refuses. Two approvals of the same action authorize exactly two anchor writes.
- **Anything that is itself sensitive is an anchor, never an effect.** S3 must classify every guarded write into exactly one of the two, and the S3 review checks that table.
- **Session attribution:** a grant from session A can never be claimed for a write attributed to session B. S3 must take the acting session from the authenticated request path, the same session `stepup_consume` was called for, never from a free parameter.
- **No banking grants:** a consumed grant can be claimed only in the transaction that consumed it, so nothing can be consumed now and used later. A rolled-back transaction rolls back its consumption, so the grant stays single-use.

The tests are in `tests/stepup/test_stepup_db.py` ("S3's interface").

## S2: API integration

### Endpoints (`app/routers/mfa.py`, under `/api/v1/auth/mfa`)
| Endpoint | What it does |
|---|---|
| `GET /status` | Enforcement state, this session's `aal`, `mfa_required`, verifier state, this admin's passkeys. |
| `GET /credentials` | This admin's passkeys: fingerprint, status, dates. Never key material; listed by the verifier, since the API's roles cannot read the table. |
| `POST /registration/options`, `POST /registration/verify` | A new passkey, stored **pending** until the operator approves it. |
| `POST /assertion/options` `{action, target, params}`, `POST /assertion/verify` `{challenge_id, credential}` | `session.aal2` gives this session aal2. Any other action gives a **one-time grant** for exactly that action, target and params (2 minutes), sent back as `X-Step-Up-Grant`. |

- **Who may call:** every endpoint needs an admin session cookie, and every POST also needs an allowlisted Origin and the session's CSRF token.
- **Identity:** the administrator and the session come **only** from the server-side session. Request bodies refuse extra fields, so a `user_id` or `session_id` in a body is a 422.
- **Rate limits:** per admin and per IP in the API (`auth:mfa*`), plus the verifier's own per-admin limits.
- **Errors** are `{"error", "reason", ...}` with reasons such as `mfa_required`, `step_up_required` (with the exact `step_up: {action, target, params}` to approve), `step_up_refused` (with `detail`), `stepup_unavailable` and `stepup_not_configured`.
- **Fail closed:** with no verifier (setting unset, socket down), no registration, assurance or grant is possible: those endpoints answer 503. Admin access is unchanged while enforcement is `draft`.

### Routes bound to actions (`app/stepup/actions.py`, `ROUTES`)
S3 changed the parameters: they are now **exactly what the database reads back from the row it writes**, normalized
as stored (UUIDs lowercase and hyphenated, addresses trimmed and lowercased, the creator fields as
`AdminService.creator_fields` stores them). The frontend never has to guess: the route's `403 step_up_required`
answer carries the exact `{action, target, params}` to approve.

| Route | Action | Target | Params (as the database derives them) |
|---|---|---|---|
| `POST /api/v1/admin/creators/{id}/activate` | `creator.activate` | `creator:{id}` | `{expected_status}`. Unchanged by automatic activation (migration 0042): the manual route always claims this grant under `active` |
| `POST /api/v1/admin/creators/{id}/reactivate` | `creator.reactivate` | `creator:{id}` | `{expected_status}` |
| `POST /api/v1/admin/creators` | `creator.create` | `creator:new` | `{slug, name, razorpay_account}` |
| `POST /api/v1/admin/creators/{id}/owner` | `creator.owner.assign` | `creator:{id}` | `{user_id}` |
| `POST /api/v1/admin/creators/{id}/owner/transfer` | `creator.owner.transfer` | `creator:{id}` | `{user_id, expected_owner_id}` |
| `POST /api/v1/admin/applications/{id}/approve` | `application.approve` | `application:{id}` | `{slug, name, razorpay_account, email}`: `email` is the applicant's address, lower-cased (NV-3, migration 0037) |
| `POST /api/v1/admin/users/{id}/kyc/payout-hold/clear` | `kyc.payout_hold.clear` | `user:{id}` | `{hold_id}`: the user's open payout hold (migration 0041 adds the action and anchors `kyc_clear_payout_hold`) |
| `POST /api/v1/admin/agency-applications/{id}/approve` | `agency.application.approve` | `agency-application:{id}` | `{email, organization_name}`: the application's contact address and organisation name as stored (migration 0062 adds the action and anchors `agency_application_approve`) |
| `POST /api/v1/admin/agencies/{id}/owner-invite` | `agency.owner.invite` | `agency:{id}` | `{email}`: the application's contact address (migration 0063) |
| `POST /api/v1/admin/agency-affiliations/{id}/resolve`, decision `clear` only | `agency.affiliation.clear` | `agency-affiliation:{id}` | `{}` (migration 0064) |
| `POST /api/v1/admin/agencies/{id}/suspend` | `agency.suspend` | `agency:{id}` | `{cause}` as sent (migration 0080) |
| `POST /api/v1/admin/agencies/{id}/reinstate` | `agency.reinstate` | `agency:{id}` | `{}` (migration 0080) |
| `POST /api/v1/admin/agencies/{id}/classification` | `agency.classify` | `agency:{id}` | `{classification}` as sent: `real` or `test`. Required in `draft` too (migration 0108) |
| `POST /api/v1/admin/creators/classification` | `creator.classify` | `creators:{sha256}`: the creator ids, sorted and joined by `,`, so another list needs another approval | `{classification, creators}`: `real` or `test`, and how many creators (1 to 100). Required in `draft` too (migration 0110) |
| `POST /api/v1/admin/agencies/{id}/held-commission/release` | `agency.commission.release` | `agency:{id}` | `{count, currency, digest, net_minor, reason}` (migration 0113): `digest` is the SHA-256 of the lines `donation id:net amount`, sorted by id and joined by newlines. Always needs a grant, also while enforcement is draft |
| `POST /api/v1/admin/agencies/{id}/verification`, `verify` | `agency.verification.record` | `agency:{id}` | `{action, country_code, legal_name, organization_type, registration_id, tax_id_type, tax_id, registered_address, payout_method, account_last4, bank_code, beneficiary_ref, reason, evidence_sha256}` as stored, `null` where absent; `evidence_sha256` is the SHA-256 of the evidence's canonical JSON. Required in `draft` too (migration 0133) |
| `POST /api/v1/admin/agencies/{id}/verification`, `revoke` | `agency.verification.record` | `agency:{id}` | `{action, reason, evidence_sha256}` as stored, and `verification_id`: the verification it ends. Required in `draft` too (migration 0133) |
| `POST /api/v1/admin/agency-termination-requests/{id}/approve` | `agency.affiliation.terminate` | `agency-affiliation:{id}` | `{cause}`: `agency_request` or `creator_request`, whichever side the request came from (the one passkey of 0070's termination, called in the same transaction by `agency_termination_request_decide`, migration 0120) |
| `POST /api/v1/admin/agency-termination-requests/{id}/refuse` | `agency.termination_request.refuse` | `agency-termination-request:{id}` | `{}` (migration 0120 adds the action and anchors `agency_termination_request_decide`) |
| `POST /api/v1/admin/kyc/identity-matches/{id}/resolve` | `kyc.identity_match.resolve` | `identity-match-case:{id}` | `{decision}`. Required in `draft` too (migration 0082) |
| `POST /api/v1/admin/agency-affiliations/{id}/commission-rates` | `agency.commission.set` | `agency-affiliation:{id}` | `{rate_bp, effective_from}`: the rate in basis points and its start as epoch seconds, as the database receives them (anchored in `agency_commission_rate_set`) |
| `POST /api/v1/admin/agency-affiliations/{id}/terminate` | `agency.affiliation.terminate` | `agency-affiliation:{id}` | `{cause}` as sent (migration 0070 adds the action and anchors `agency_affiliation_terminate`) |
| `POST /api/v1/admin/agencies/{id}/close` | `agency.close` | `agency:{id}` | `{cause}` as sent (migration 0070 adds the action and anchors `agency_close`) |
| `POST /api/v1/admin/agencies/{id}/invoice-thresholds` | `agency.invoice_threshold.set` | `agency:{id}` | `{currency, minimum_minor}` as sent (migration 0074 adds the action and anchors `agency_invoice_threshold_set`) |
| `POST /api/v1/admin/agency-invoices/{id}/decision` | `agency.invoice.decide` | `agency-invoice:{id}` | `{action}` as sent (migration 0074 adds the action and anchors `agency_invoice_decide`) |
| `POST /api/v1/admin/agency-invoices/{id}/clearance` | `agency.invoice.clear` | `agency-invoice:{id}` | `{invoice_number, agency, amount_minor, currency, payee_verification}` as stored; `GET` on the same path returns them as `sign`. Required in `draft` too; only the recorded owner account (9144) |
| `POST /api/v1/admin/agency-invoices/{id}/clearance/release` | `agency.invoice.clearance.release` | `agency-invoice:{id}` | nothing yet: the database refuses every release (`waiting_time_not_set`), so no passkey is asked for (9144) |
| `POST /api/v1/admin/agency-invoices/{id}/transfer-report` | `agency.transfer.report` | `agency-invoice:{id}` | `{agency, amount_minor, currency, reference, paid_on, transferred_at, reason, documents, corrects}`, null where missing. Required in `draft` too (9144) |
| `POST /api/v1/admin/agency-transfer-exceptions/{id}/resolution` | `agency.transfer.exception.resolve` | `agency-transfer-exception:{id}` | `{invoice, agency, amount_minor, currency, reference, outcome, reason, documents}`. Required in `draft` too; only the recorded owner account (9144) |
| `POST /api/v1/admin/payouts/batches/{id}/approve` | `payout.batch.approve` | `payout-batch:{id}` | `{digest}`: the batch's line digest as reviewed. **Required in `draft` too**, and the approver is the grant's user, which must be the owner account recorded in `ledger_payout_approval_policy` (migration 0090, shadow payout batches) |
| `POST /api/v1/admin/payouts/batches/{id}/reject` | `payout.batch.reject` | `payout-batch:{id}` | `{reason}`, spaces trimmed as the database trims it. Required in `draft` too (0090). Recorded owner account only, for an open, approved or manifested batch; an exported batch refuses (0097, owner decision 12-13) |
| `POST /api/v1/admin/payouts/batches/{id}/manifest` | `payout.manifest.export` | `payout-batch:{id}` | `{}`. Required in `draft` too (0090) |
| `POST /api/v1/admin/ledger/settlements/import` (not a dry run) | `ledger.settlement.import` | `settlement-file:{sha256}` | `{provider, rows, sha256, amount_unit}`, all strings: the provider, the row count, the SHA-256 the server computed from the uploaded bytes and whether amounts are read as `minor` or `major` units. Only the recorded owner account, since 0124 (migration 0094 adds the action and anchors `ledger_settlement_import`; a grant is required even in draft, and the dry run `?dry_run=true` needs none because it writes nothing) |
| `POST /api/v1/admin/ledger/settlements/receipts` | `ledger.settlement.receipt` | `settlement-receipt:{documents_sha256}`, or `settlement-receipt-withdraw:{id}` for amount 0 | `{provider, stage, settlement_ref, reference, currency, amount_minor, received_on, bank_last4, note, supersedes, documents_sha256}`: every value stored, null where missing. Required in `draft` too; only the recorded owner account; nothing is paid (migration 0124, placeholder 0124) |
| `POST /api/v1/admin/ledger/settlements/transfers` (not a dry run) | `ledger.settlement.transfer` | `settlement-transfer:{SHA-256 of the canonical params}` | the whole record: `{source_currency, sent_minor, received_inr_paise, rate, reference, sent_on, received_on, note, supersedes, payouts, deductions, retentions, documents_sha256}`, null where unknown. **Closed (gate P-14):** the database refuses every transfer before a passkey is asked for (migration 0124, placeholder 0124) |
| `POST /api/v1/admin/payouts/batches/{id}/export` | `payout.batch.export` | `payout-batch:{id}` | `{}`. Required in `draft` too; only the recorded owner account; one export per batch, every later call re-delivers the identical stored bytes and needs its own fresh grant (migration 0097, export only: nothing is paid) |
| `POST /api/v1/admin/applications/{id}/invite` | `application.invite` | `application:{id}` | `{}` (the application's own address and creator: the database checks both). Grant optional since onboarding Stage 2 (Q3): the route never asks for one, in either state; without one the invitation is issued by `onboarding_issue_invite` on `hyperchat_lifecycle` (migration 0038, docs/onboarding.md); a presented one is consumed and claimed here |
| `POST /api/v1/auth/invites` **with `role: admin` or a `streamer_id`** | `admin.invite` | `invite` | `{email, role, streamer_id}` |
| `PATCH /api/v1/admin/users/{id}` | `admin.user.change` | `user:{id}` | the account's **resulting** `{role, is_active, streamer_id}` |
| `PUT /api/v1/admin/users/{id}/email` | `admin.user.email` | `user:{id}` | `{email}` |
| `POST /api/v1/admin/partner-keys` | `partner_key.create` | `partner_key` | `{partner_slug}` |
| `PUT /api/v1/admin/creators/{id}/soundboard` | `creator.soundboard` | `creator:{id}` | `{enabled}` (SEC-A) |
| `POST /api/v1/admin/applications/{id}/reopen` | `application.reopen` | `application:{id}` | `{}` (the note only annotates; SEC-A) |
| `POST /api/v1/admin/applications/{id}/reject` | `application.reject` | `application:{id}` | `{email, reason, reviewed_at_us}`: the applicant's address in lower case, the reason as stored (runs of spaces as one), and when the application was last decided, in microseconds since 1970, or null. Required in `draft` too (migration 0136) |
| `POST /api/v1/admin/agency-applications/{id}/reject` | `agency.application.reject` | `agency-application:{id}` | `{email, organization_name, reason}`. Required in `draft` too (0136) |
| `PUT /api/v1/dashboard/streamers/{slug}/name`, an administrator only | `creator.rename` | `creator:{id}` | `{name, old_name}`: the new and the present name. Required in `draft` too (0136). The creator's owner needs no passkey |

- **SEC-A actions:** `creator.soundboard` and `application.reopen` (migration 0037: added to the action CHECK, and
  anchored on `streamers.soundboard_enabled` and on `user_signups.review_status` rejected → submitted). Without
  0037 the verifier cannot issue a challenge for them and `active` refuses both routes.
- **Rejections and administrators' renames (0136):** the database reads the parameters from the row it writes, so the
  approval fits only that application or creator in the state the administrator saw. `reviewed_at_us` and `old_name` are
  that state: after a reopening or another rename an older approval is refused. An agency application is decided once.
  The stored reason never changes after the approval, and no application can be created already rejected.
  A creator's name changes only together with its record (checked at commit). The creator's owner renames without a passkey.
- **Manual invitations and notes need no passkey (owner, 2026-12-22).** An invitation that gives authority (an administrator, or an account linked to a creator) is `admin.invite`. The
  one without a passkey (`onboarding_issue_invite`) goes only to the address of an application that a passkey approved,
  for the creator that approval made, and only while that creator has no owner.
- **Unbound actions:** `mfa.credential.revoke` (passkeys are revoked by the operator only) and `creator.fee_rate.set`
  (0067; no admin route yet).
- **Not step-up actions (aal2 only once enforcement is active):**
  - defensive actions: suspend, restrict, revoke grace, revoke sessions, revoke a partner key
  - reads
  - ordinary invitations (no admin role, no creator link)
- **Not bound (cosmetic, set at creation):** a new creator's `brand_color` and `order_prefix` (an explicit value, or
  the one the database assigns from the slug when none is given; migration 0049 makes it immutable for every role, so
  there is no change path to anchor). A grant never
  authorizes "this action in general": its parameter hash binds the values above.

### Transaction boundaries
- **The consumption is inside the operation's transaction.** Each bound route's repository method calls `public.stepup_consume(grant, admin, session, action, target, params_hash)` **first inside the same transaction as the operation**, on the role that performs it:
  - `hyperchat_lifecycle` for activate and reactivate (with the `kyc_change_creator_status` call)
  - `hyperchat_auth` for user, email and admin-invite changes and, since migration 0118, for creator owners and
    application invitations
  - `hyperchat_app` for creators, application decisions and partner keys

  All three got EXECUTE in 0025, so S2 needs **no new database privileges**.
- **A refused grant** (`mismatch`, `consumed`, `expired`, `credential_revoked`, `not_admin`, `session_invalid`, `not_found`) raises and rolls the operation back.
- **A refused operation** (a stale compare-and-set, a claimed creator, an unknown user, nothing changed, an exception) rolls the **consumption** back too (`psycopg.Rollback`). A grant is spent only by the operation it approved, and stays usable for a retry within its 2 minutes.
- **Concurrency:** two requests with one grant serialize on the grant's row, and exactly one succeeds.

### Compatibility while `draft`
- **`draft`:** a bound route without `X-Step-Up-Grant` still works, so existing admins are not locked out before enrolling. The exceptions are the routes marked "required in `draft` too" above (identity-match resolve, payout batches, settlement import): they refuse without a grant, so they cannot be used until the verifier is installed and a passkey is approved. With a grant it is consumed and must be valid (fail closed): since S3 the database also refuses the write when the presented grant does not match it.
- **`active`** (only by the operator, after its separate approval): `require_admin` needs aal2 (passkey endpoints excepted), a bound route without a grant answers `step_up_required`, and **the database refuses the write itself** without a matching grant (S3), whatever the caller.

### Google sign-in for administrators
- **Never by email:** a Google account whose (even verified) email matches an administrator **no longer links or signs in**, at three layers:
  - `AuthService.google_login` refuses: 403 "Administrators sign in with their password and passkey".
  - `AuthRepository.google_sign_in` re-checks under the user-row lock.
  - **Migration 0026** refuses every API role, `hyperchat_auth` included, a new identity for an administrator, or moving an identity onto one.
- **Unchanged:** an identity linked to an administrator before (or by the operator) keeps working, and only that exact Google subject does. Non-admin email linking is unchanged.
- **Self-service Google linking for administrators is permanently off.** That covers every lifecycle path:
  - **Email change (D11):** the admin's identities are removed and **not** re-linked by the new email.
  - **Admin invitation:** the new account starts without a link.
  - **Passkey recovery** (`stepup_recover_admin`): ends sessions and passkeys but **keeps** an existing link. Google alone never restores aal2.
  - **Deactivation and reactivation:** keep the link (no sign-in while deactivated).
  - **Promotion:** stays impossible (0024).
  - **Demotion:** turns the account into an ordinary user, with ordinary linking.
- **Operator-verified linking (migration 0026): the only way an administrator gets a Google link.**
  - **Why nothing from the API counts.** A first version recorded "link requests" through `hyperchat_auth` and showed the person a reference code. Review showed a compromised API or `hyperchat_auth` can fabricate such a request, for any administrator and an attacker's Google subject. A code shown by the API proves nothing about which Google account the person controls. That table and the codes were removed: **the API records and shows nothing about linking**, and no API role can link an administrator's identity (0026 guard) or call the link function (owner only).
  - **What the operator verifies, both required:**

    | Fact | How |
    |---|---|
    | **Administrator's identity** | Out of band, by the operator: in person, or a call to a number the operator already had. Never a channel the API supplied. The administrator also states which Google address they will use. `--verified-by` records how this was done. |
    | **Control of that exact Google account** | `python -m app.stepup.operator link-google --email ADMIN --expect-google-email GOOGLE --verified-by TEXT --operator NAME --confirm-database DB` starts Google's **device sign-in** for the **operator's own OAuth client** (`HYPERCHAT_OPERATOR_GOOGLE_CLIENT_ID` / `_SECRET`, a "TVs and limited input devices" client, kept outside `api.env`; the tool refuses the API's client id). It prints a Google URL and a code. **The administrator completes the sign-in on their own device while the operator is in contact.** The ID token comes **directly from Google to the tool over TLS**, never through the API. |

  - **What the tool checks on the ID token:**
    - its signature against Google's published keys
    - the issuer
    - the audience (the operator's client, so a token minted for the API's client is useless)
    - issued within 10 minutes
    - a verified email equal to `--expect-google-email`
  - **What gets linked:** the token's **subject**, which nobody types or relays.
  - **`admin_link_google_identity()` (owner only)** links only to an **active administrator** and requires the verification record. It never moves a Google account already linked to any account (`subject_in_use`). It is audited in `stepup_events` (`identity_linked`, with operator, `verified_by`, Google email and method).
  - **What the database cannot do:** it cannot check a Google signature. That is why the function trusts only the owner, i.e. the operator's tool on the server, with the same trust as passkey approval.
  - **Refused, linking nothing (tests):**
    - a wrong Google account (email), or a token for the API's client
    - a wrong issuer, an unverified email, a stale token
    - another signing key
    - the person declining, the code expiring
    - an empty `--verified-by`, the wrong database
    - a non-administrator target (refused before anyone is asked to sign in)
    - a Google account in use
  - **Deployment ([APPROVAL]):** create the operator's device-flow OAuth client in Google Cloud. Its id and secret live only in the operator's root-only environment on the server. The server must be able to reach `oauth2.googleapis.com` and `www.googleapis.com` while the operator runs the command.

### Deployment additions (each [APPROVAL])
- **`HYPERCHAT_STEPUP_SOCKET`** in `api.env` (commented in the templates; set it only once the verifier is installed).
- **Operator Google client** for `link-google` (only if administrators need Google sign-in): `HYPERCHAT_OPERATOR_GOOGLE_CLIENT_ID` / `_SECRET` in the operator's root-only environment, never in `api.env`.
- **Migration 0026** after 0025.
- **No new roles or grants.** The API's existing unit can connect to the socket: AF_UNIX is allowed, and a read-only `/run` does not block connecting to a socket.

## S3: database enforcement (migration 0027)

### How a guard decides
- **Who is guarded.** A guard fires when the **login** role (`session_user`) is one the API connects as:
  `hyperchat_app`, `hyperchat_worker`, `hyperchat_auth`, `hyperchat_lifecycle` or `hyperchat_stepup`. Keying on the
  login role, not `current_user`, means a SECURITY DEFINER function those roles call (`kyc_change_creator_status`)
  is guarded too, and so are writes from foreign-key cascades and other triggers in their transactions.
- **Anchor** (`stepup_authorize(action, target, params, anchor)`): the target and the parameters are derived **from
  the row being written**, the hash is computed in SQL (`stepup_params_hash`: byte for byte the API's canonical JSON,
  tested against the shared vectors), and exactly one grant **consumed in this transaction** for exactly that action,
  target and hash is claimed (`stepup_claim`). The administrator and session are the grant's: `stepup_consume`
  accepted it only for the API's authenticated administrator and session, so nothing the caller passes to the guard
  names them.
  - none, enforcement `active`: refused;
  - none, `draft`, but this transaction consumed **any** grant, claimed by its own anchor or not: refused. A
    presented grant authorizes its own write and never lets a second sensitive write through the legacy path
    (review of PR #76; `test_a_claimed_grant_never_carries_a_second_sensitive_write`, draft and active);
  - none, `draft`, no grant presented at all: allowed (the legacy path). A consumption rolled back with its
    savepoint left no trace, so it counts as not presented.
- **Effect** (`stepup_effect_or_legacy(action, target, params, effect)`): needs the grant that action claimed in
  this transaction **for exactly these parameters**; each named effect once per grant (`stepup_effect`). Its legacy
  path has the same rule: only in `draft`, only when no grant was presented.
- **Fail closed.** No branch allows a write because data is missing: an unreadable enforcement state, a missing
  creator row or a malformed parameter all end in the refusing branches. A failed, refused or no-op operation rolls
  its transaction (or savepoint) back, and the consumption and claim with it: the grant is not spent.

### Inventory and guard matrix
Every write path to the tables below was traced (repositories, services, definer functions, triggers, cascades).

| Sensitive write | Path (role) | Anchor / effect | Action, target, params derived from the row |
|---|---|---|---|
| `streamers.status` pending → active | `kyc_change_creator_status` (definer, `hyperchat_lifecycle`) | anchor `streamers.status` | `creator.activate`, `creator:<id>`, `{expected_status: OLD.status}`. Exception (0042): no grant for the transition of `onboarding_auto_activate` (EXECUTE `hyperchat_lifecycle` only, the operator switch on): `session_user` `hyperchat_lifecycle`, an `onboarding_activations` row for this creator written in THIS transaction (no runtime role can write one; a setting never opens it), and no grant consumed in the transaction. `kyc_change_creator_status` on the same role still needs the grant |
| `streamers.status` suspended → active | same | anchor `streamers.status` | `creator.reactivate`, same |
| `streamers.user_id` NULL → u | `AdminRepository.assign_owner` (`auth` since 0118) | anchor `streamers.user_id` | `creator.owner.assign`, `creator:<id>`, `{user_id}` |
| `streamers.user_id` u → v | `AdminRepository.transfer_owner` (`auth` since 0118) | anchor `streamers.user_id` | `creator.owner.transfer`, `creator:<id>`, `{user_id, expected_owner_id: OLD.user_id}` |
| old owner's `users.streamer_id` → NULL | same transaction | effect `old_owner_unlinked` | only the account the claimed transfer names as previous owner |
| `INSERT streamers` | `AdminRepository.create_creator` (`app`) | anchor `streamers.insert` (checked at commit) | `creator.create`, `creator:new`, `{slug, name, razorpay_account}` |
| `INSERT streamers` for an approval | `ApplicationRepository.approve` (`app`) | effect `creator_created` (checked at commit) | of the approval that references it |
| `user_signups.review_status` → approved | same | anchor `user_signups.review_status` | `application.approve`, `application:<id>`, `{slug, name, razorpay_account}` of the referenced creator, which must have been created in this transaction and be unclaimed, plus `email`: lower(user_signups.email) (0037; the creator_created effect hashes the same); an API role may never change `user_signups.email` (0037) |
| `INSERT user_invites` with `signup_id` | `ApplicationRepository.issue_invite` (`auth` since 0118) | anchor `user_invites.insert` | `application.invite`, `application:<signup>`, `{}`; the row must carry the approved application's own address and creator, role `streamer`. Exception (0038): no grant for the insert of `onboarding_issue_invite` (EXECUTE `hyperchat_lifecycle` only): `session_user` `hyperchat_lifecycle`, the token hash it announced in this transaction, the application's exact address, and no grant consumed in the transaction |
| `INSERT user_invites` role admin or with `streamer_id` | `AuthRepository.create_invite` (`auth`) | anchor `user_invites.insert` | `admin.invite`, `invite`, `{email (lowercase), role, streamer_id}` |
| `users.role` / `is_active` / `streamer_id` | `AdminRepository.update_user` (`auth`); `transfer_owner` (`auth` since 0118) | anchor `users.privileges` | `admin.user.change`, `user:<id>`, the resulting `{role, is_active, streamer_id}` |
| `users.email` | `AdminRepository.change_email` (`auth`) | anchor `users.email` | `admin.user.email`, `user:<id>`, `{email (lowercase)}` |
| `INSERT partner_api_keys` | `PartnerRepository.create_key` (`app`) | anchor `partner_api_keys` | `partner_key.create`, `partner_key`, `{partner_slug}` |
| `streamers.soundboard_enabled` (0037) | `AdminRepository.set_soundboard_eligibility` (`app`) | anchor `streamers.soundboard_enabled` | `creator.soundboard`, `creator:<id>`, `{enabled: NEW}` |
| `user_signups.review_status` rejected → submitted (0037) | `ApplicationRepository.reopen` (`app`) | anchor `user_signups.reopen` | `application.reopen`, `application:<id>`, `{}` |

**Closed outright for every API role** (no grant makes them possible; `hyperchat_auth` included, which 0024 did not
cover):
- removing a creator's owner (`streamers.user_id` → NULL, also through the `ON DELETE SET NULL` cascade of deleting
  the owner's account);
- changing `streamers.created_at` (an approval relies on it);
- changing an approved application's status, address or creator, or inserting an application that is already
  approved or linked to a creator or invitation;
- changing an invitation in any way except accepting it (now, once, only while unrevoked and unexpired, with the
  accepting account, by `hyperchat_auth`, **with the invitation's own token**) or revoking it (now, once); inserting
  an invitation that is already accepted or revoked; recording who accepted it (`accepted_user_id`) anywhere but in
  the acceptance's own transaction, or for an account without the invitation's address;
- pointing an application's `invite_id` anywhere but at an invitation issued for it in the same transaction
  (clearing it is allowed only when that invitation was deleted: the cleanup's `ON DELETE SET NULL`);
- changing a partner key except recording its use or revoking it (no new hash, partner, or un-revoking);
- inserting an account with role admin or a creator link, except through the two internal paths below.

**Internal paths (no administrator action; authorized by what they carry):**
- **Invitation acceptance** (`hyperchat_auth`, `AuthRepository.accept_invite`): the account an invitation accepted
  **in this transaction** creates or upgrades (same address, role and creator; never to admin by update), and the
  unclaimed creator an application invitation accepted in this transaction claims for that account. The
  invitation's issue was the guarded anchor; its token is the user's authorization, and the database checks it:
  `accept_invite` presents the raw token for its transaction only (`set_config('hyperchat.invite_token', …, true)`)
  and the guard accepts the invitation only when its SHA-256 equals `token_hash`. A database role alone (an
  injection, a leaked connection) never sees a token, so it cannot fabricate the acceptance these exceptions trust.
  The token is a bound parameter; keep PostgreSQL statement logging off (the default) so it never reaches server
  logs.
- **Bootstrap** (`hyperchat_auth`, `AdminRepository.bootstrap_admin`): an admin row only while no active
  administrator can sign in (as 0024).

**Not guarded, by design** (no new authority): suspension, KYC restrictions, grace revocation, session revocation,
partner-key revocation, rejecting an application, notes, `user_signups.invite_id` bookkeeping,
ordinary invitations, the creator dashboard's own settings (`WRITABLE_SETTINGS` excludes owner, status and
account columns), the Razorpay account column (only `primary` is allowed by 0018 and the
lifecycle function compare-and-sets it at activation). Payouts and wallet are out of scope. (Reopening an application
and soundboard eligibility are anchored since 0037.)

**New creators (0044, security audit run-4):** an API role may never insert a creator that is already claimed
(`user_id` set) or soundboard-enabled, in any enforcement state. The creator INSERT anchor binds only slug, name and
account, so ownership and eligibility always arrive through their own UPDATE-time anchors (`creator.owner.assign`,
`creator.soundboard`) instead of riding a `creator.create` or `application.approve` grant.

### Privileged exceptions (the trusted boundary)
- **The operator** (logged in as `hyperchat_migrator`, acting as `hyperchat_owner`): migrations, the legacy import,
  `app.stepup.operator`, `app.kyc.operator` and test fixtures. Not guarded: whoever holds it can already change the
  guards themselves. It must stay out of reach of every API process (S0's `pg_ident` and file-ownership checks).
- **Root on the server**: everything (host hardening).
- No other exception exists: there is no permissive fallback when the verifier, a grant or the enforcement state is
  unavailable.

### Role and privilege changes
- None granted. Every new function (`stepup_canonical_json`, `stepup_params_hash`, `stepup_authorize`,
  `stepup_effect_or_legacy`, the six guard functions) is owned by `hyperchat_owner`, SECURITY DEFINER where it
  must call the owner-only `stepup_claim`/`stepup_effect`, pins `search_path = pg_catalog, public, pg_temp`, and
  has EXECUTE revoked from PUBLIC and every runtime role (tested). 0027 neither grants nor restores any table or
  function privilege revoked by 0024–0026 (the migration test compares every runtime privilege before and after).
- Guard triggers are named `aac_…` so they run after 0024's `aaa_…` and 0026's `aab_…` guards.

### What a compromised API role can no longer do (tests: `tests/stepup/test_stepup_enforcement_db.py`)
With enforcement `active`, connecting as the API's own roles and issuing the SQL directly (no grant): every row of
the matrix above is refused, including through the lifecycle definer function. A grant from a real ceremony
authorizes exactly its own write, once, in its own transaction: not a second write, not another action, target,
parameter set, administrator or session, not in a later transaction, not twice under concurrency; a rolled-back
savepoint returns the claim and a rolled-back consumption returns the grant. `test_mfa_api.py` drives every route
end to end with real `active` enforcement and deliberately un-normalized input.

**Still possible for a compromised API process** (unchanged by S3): waiting for a genuine ceremony and then
performing exactly what it approved (the administrator saw and signed that action); everything in "What each
compromised identity can and cannot do" above; ordinary-user account takeover (stage 3); and, as before,
`kyc_change_creator_status`'s `p_actor` is recorded as given (the grant, not `p_actor`, is the authority). Since migration
0135 it must be an administrator who is signed in.

### Limits
- A compromised API **process** (not just a database role) sees invitation tokens when it issues them and could
  accept those; every such invitation was issued through a guarded anchor an administrator approved.
- Guards cannot be switched off by the API roles: `session_replication_role` and `ALTER TABLE … DISABLE TRIGGER`
  need superuser or ownership; `SET CONSTRAINTS … IMMEDIATE` only runs the deferred creator check earlier.
- The first activation (`creator.activate`) is covered by the same guard branch as reactivation and by the
  DB tests, but the end-to-end API test drives reactivation (first activation needs a KYC-approved owner fixture).
- Tested on PostgreSQL 17 in CI, the only version DEV and production run.

### S3: activation prerequisites (each separately approved)
Activation stays the operator's (`stepup_enforcement` changes only as `hyperchat_owner`, and 0025 refuses it while
any active administrator has fewer than two active passkeys). On DEV only the migrations in 1 and 8 are in place;
the verifier, the passkeys and the rehearsals are not. Before activation is even requested:
1. 0025, 0026, 0027 and 0028 deployed and the API on the matching release (with the post-S3 closure below), on the
   target environment.
2. The verifier installed and healthy on its own OS user, socket and role; `check_isolation.sh` all `OK`; the API's
   OS user not mapped to `hyperchat_migrator`, `hyperchat_owner` or `hyperchat_stepup`.
3. Every active administrator has **at least two approved passkeys** (`readiness` reports ready).
4. Operator access tested: the migrator login from root works, `app.stepup.operator list/readiness` runs, and the
   recovery path (`recover`, re-registration, `approve`) has been rehearsed with a test administrator.
5. Rollback and lockout recovery rehearsed: `python -m app.stepup.operator enforcement-draft --reason … --operator …
   --confirm-database …` (post-S3 A5; immediate, no deploy, audited); `downgrade 0026` removes the guards entirely if
   ever needed.
6. A full rehearsal on DEV first: activate, perform each sensitive action from the frontend with a passkey, confirm
   a write without a grant is refused, return to `draft`.
7. The frontend's ceremony UI works on the target: without it no administrator can produce a grant. The admin app has
   the code (`frontend/apps/admin/lib/webauthn.ts`, `stepup.ts`); it cannot be exercised before the verifier is installed.
8. The SEC-A migration 0037 (`creator.soundboard`, `application.reopen` in the action CHECK, plus their anchors) is
   deployed; without it soundboard eligibility and application reopen are refused once `active`.
9. A missing `stepup_enforcement` row (SEC-F) is treated as enforced by the database and answers
   `503 stepup_unavailable` on every admin route in the API: restore the row, never delete it.

### The recorded administrator (migration 0117)
A grant proves who approved; a record names who did it. `stepup_actor_guard` ties the two: in a transaction that spent
a grant, a guarded column (`reviewed_by`, `invited_by`, `actor_user_id`, ...) takes only the grant's administrator,
whoever writes it. `stepup_actor_records` (append-only, readable by `hyperchat_readonly`) keeps one row per recorded
name: `grant_id` set = proven by a passkey, NULL = not proven (no passkey needed, or step-up in draft), no row =
recorded before the migration. Migration 0135 adds three rules. The order no longer matters: a
grant is refused when another name was recorded before it in the same transaction. Two administrators' grants never go
into one transaction. And `grant_id` is set only on a row that the grant's own action writes about its own target
(details: `docs/admin-audit-log.md`). Every column and function, with the reason for each one without a guard, is listed in
`backend/tests/stepup/test_actor_guard_db.py`; a new one fails there until it is classified.

## Post-S3 closure: admin assurance everywhere, admin session limits, audited rollback (migration 0028)

Findings A1, A4 and A5 of the post-S3 audit (main `ff9fc2d`).

### A1: one assurance rule for acting as an administrator
`app.auth.dependencies.require_admin_assurance(request, session)` is the single rule: while enforcement is `draft`
nothing more is needed; once it is `active` the session must hold aal2, or the answer is `403 mfa_required`. It is
applied wherever administrator authority is used, not only under `/api/v1/admin`:

| Path | How an administrator reaches it | Check |
|---|---|---|
| `/api/v1/admin/**` (incl. KYC admin and partner keys) | `require_admin` | `require_admin_assurance` |
| 31 creator routes (dashboard settings, donations and CSV export, moderation, moderators, OBS tokens, replay, soundboard, transcriptions, `GET /streamers/{s}/access`) | `require_streamer_access` → `access_via() == "admin"` | `require_admin_assurance` when the access is an administrator's |
| `POST /api/v1/realtime/pusher/auth`, dashboard channel | `RealtimeService.authorize_session` → `access_via() == "admin"` | the same rule, passed in by the route; a caller that cannot check assurance never gets an admin signature (fails closed) |

- **Unchanged:** owners and linked staff (their access is not administrator authority); CSRF and Origin (checked
  first); the passkey endpoints (`require_admin_enrolling`: enrollment and ceremonies at any assurance level);
  `GET /me/streamers` (only the caller's own creators plus the `is_admin` flag); OBS-token routes and overlay
  channels (a token, not a session).
- **Tests:** `tests/stepup/test_admin_assurance_db.py` with real `active` and `draft` enforcement: an aal1
  administrator is refused on every creator area, read and write, and on the dashboard channel; owners and linked
  staff are not; a ceremony restores access; expired assurance removes it although the session lives on.

### A4: administrator sessions
| | Administrators | Everyone else (unchanged) |
|---|---|---|
| Idle | 2 hours (`HYPERCHAT_ADMIN_SESSION_IDLE_HOURS`) | 7 days |
| Absolute | 12 hours (`HYPERCHAT_ADMIN_SESSION_ABSOLUTE_HOURS`) | 30 days |

- **Where:** in the database, on every request. The session insert (password, Google, invitation acceptance) sets
  the admin limits from the account's role; the per-request validation slides an admin's idle expiry by 2 hours,
  never past the absolute one, and also ends an admin session 12 hours after its creation or 2 hours after its last
  use, so sessions issued before this change are held to the limits too. The cookie's lifetime follows the
  session's own expiry (convenience only).
- **Assurance:** aal2 lasts at most 12 hours and never past its session (the verifier clamps it), so an admin
  session never outlives its sign-in by more than 12 hours, and lost assurance is never regained by the session
  alone: a new ceremony is needed (A1 makes that true on creator routes too).
- **Conflict check:** no recorded product decision fixes administrator session lengths; 7 / 30 days are the
  general defaults (`session_idle_days` / `session_absolute_days`) and stay so for everyone else. The admin limits
  are the values proposed in the approved MFA plan.

### A5: emergency rollback to draft
`python -m app.stepup.operator enforcement-draft --reason TEXT --operator NAME --confirm-database DB`

- **Boundary:** the operator's migration role acting as `hyperchat_owner`, as every other operator command. The
  database function `stepup_enforcement_draft(operator, reason)` (migration 0028) refuses any other role, and no
  API role may execute it or write the enforcement row.
- **What it does:** locks the row, `active` → `draft` once, recorded by the existing append-only
  `enforcement_changed` event with the operator and now the reason. Already `draft`: changes and records nothing,
  exit 0. Missing or empty reason / operator, an over-long reason or the wrong database: exit 2, nothing changed.
  Passkeys, grants, assurance and the audit history are untouched.
- **Reason storage:** `stepup_enforcement.change_reason` carries the reason given with a change into that change's
  event; the guard stores NULL afterwards, so no later change inherits it.
- **Not here:** activation stays a separately approved step (below).

### P4: audited activation (migration 0095)
`python -m app.stepup.operator enforcement-activate --reason TEXT --operator NAME --confirm-database DB`

- **Approval:** a separate owner go, after every S3 prerequisite; merging or deploying 0095 activates nothing.
- **Boundary:** `stepup_enforcement_activate(operator, reason)` is SECURITY INVOKER (search_path `pg_catalog, pg_temp`)
  and refuses any `current_user` but `hyperchat_owner`; EXECUTE is revoked from 0088's full runtime role list and
  PUBLIC, and the migration's self-check refuses to finish otherwise.
- **What it does:** locks the row, `draft` → `active` once, recorded by the `enforcement_changed` event with the operator
  and reason. Already `active`: changes and records nothing, exit 0. The 0025/0028 guard refuses it (exit 2, nothing
  recorded, still `draft`) while any active administrator has fewer than two active passkeys or none is active.
- **Rollback:** `enforcement-draft` (A5).

## Admin host (PDP v2.0 G4)

The admin app has its own host (on DEV it already runs there), so a ceremony must only be completable there. The
verifier's `HYPERCHAT_WEBAUTHN_ORIGINS` must name the admin host instead of the templates' older value; the relying-party id stays the
same (every origin must be the RP ID or a subdomain of it, `app/stepup/config.py`), so passkeys stay valid:

| Environment | `HYPERCHAT_WEBAUTHN_RP_ID` (unchanged) | `HYPERCHAT_WEBAUTHN_ORIGINS` in the template | value to install |
|---|---|---|---|
| DEV (`deploy/stepup.env.example`) | `quicktestspace.site` | `https://app.quicktestspace.site` | `https://admin.quicktestspace.site` |
| production (`deploy/stepup.env.production.example`) | `hyperchat.space` | `https://hyperchat.space` | `https://admin.hyperchat.space` |

The templates carry the new value as a comment only; the change is verifier runtime configuration, made in an
approved window before the first passkey enrollment, together with the API's `HYPERCHAT_ADMIN_ORIGINS`
(`docs/admin-auth-boundary.md` "Origin tiers").

## Canonical actions (`app/stepup/canonical.py`)

`challenge = SHA-256("hyperchat-stepup-v1\n" ‖ canonical JSON)`, where the canonical JSON object is:
```
{action, admin, expires_at, issued_at, nonce, params, params_hash, purpose, rp_id, session, target, v}
```
- **`session`** is SHA-256 of the session id; the raw id is never exposed.
- **`params_hash`** is SHA-256 of the canonical parameters. A grant carries `params_hash`, so the database can check that the **exact** parameters were approved.
- **Format rules** that keep the frontend byte-identical:
  - sorted ASCII keys, no whitespace
  - safe integers only, no floats
  - no control characters or unpaired surrogates
  - bounded sizes
- **Test vectors:** `backend/tests/stepup/canonical_vectors.json`. The frontend must reproduce them byte for byte.

## Operator tool (`python -m app.stepup.operator`, root on the server, migration role)

| Command | Effect |
|---|---|
| `list [--email]`, `readiness` | Read-only. |
| `approve --email --fingerprint --verified-by --operator --confirm-database` | Approves a pending passkey. Only after confirming **out of band** that the administrator sees exactly that fingerprint (100 bits, 5×4 base32) on the screen where they registered it. A fingerprint belonging to a different administrator, a non-pending passkey, or one older than 72 hours is refused. |
| `revoke ... --reason` | Revokes a lost or compromised passkey. It immediately invalidates its unconsumed grants and its session assurance. |
| `recover --email --reason` | All authenticators lost: revokes every passkey and ends every session. The administrator re-registers and the operator re-approves. |

Password reset, email change and Google sign-in never touch passkeys or give assurance.

## Deployment sequence (each step **[APPROVAL]**)

Where each environment stands:
- **DEV** runs on its own Oracle Cloud VM with PostgreSQL 17 (`17/hyperchat_dev`) since 2026-12-07; it is no longer on
  the VPS and no longer on PostgreSQL 15. The roles of step 2 and the migrations of steps 3 and 6 are in place. Steps 4 and 5 are not
  done: no verifier, no passkeys. Check the verifier's own `pg_ident` line before step 4.
- **Production** (the VPS, PostgreSQL 17 `17/hyperchat`) had none of it at the last read-only check: its database
  predates the step-up migrations.
- Current releases and migration heads: the deploy record of each environment. Read the live state before any step.

[`docs/operations/dev-rehearsal-0020-0028.md`](operations/dev-rehearsal-0020-0028.md) is the historical record of the
first DEV rehearsal, on the old PostgreSQL 15 cluster; do not run its commands against today's DEV.

1. **PostgreSQL version: done.** Both environments run PostgreSQL 17, and CI tests on 17 only.
2. **Roles and authentication rules**, per cluster:
   - Re-run `roles.sql` (creates `hyperchat_lifecycle`, `hyperchat_auth`, `hyperchat_stepup`).
   - Re-run `setup_cluster.sh` (`sync_pg_hba.sh` puts the rule with all login roles above the generic rule, with a backup).
   - Add the `pg_ident` lines (API user → lifecycle and auth; `hyperchat[-prod]-stepup` → `hyperchat_stepup`) and reload.
   - Then `bash deploy/check_isolation.sh dev|prod` must pass its PostgreSQL section.
3. **Migrations in order,** with the matching release: a release older than 0024 cannot run on 0024+, so code and schema
   switch together. Production needs its own approvals for every intermediate phase. Set `HYPERCHAT_DB_LIFECYCLE_USER` and `HYPERCHAT_DB_AUTH_USER` in `api.env` **before** restarting onto 0023 and 0024. KYC enforcement stays `draft`; MFA enforcement stays `draft`.
4. **Verifier install:**
   - `useradd --system --no-create-home --shell /usr/sbin/nologin hyperchat-stepup` (no supplementary groups)
   - `/opt/hyperchat-stepup` and `/etc/hyperchat-stepup` as `root:hyperchat-stepup 750`
   - `stepup.env` from `deploy/stepup.env.example` (or `.production.example`) as `root:hyperchat-stepup 640`, with the
     admin host in `HYPERCHAT_WEBAUTHN_ORIGINS` ("Admin host" above)
   - a release built like the API's, owned by root
   - units from `deploy/systemd/hyperchat[-prod]-stepup.{socket,service}`; `systemctl enable --now` the **socket**
   - `check_isolation.sh` must print only `OK`
5. **S2 (API endpoints) and enrollment.** Each administrator registers two passkeys; the operator approves each after verifying its fingerprint; `readiness` must report ready.
6. **S3:** migration 0027 after 0026 (no new roles, grants or settings; inert for callers without a grant while
   `draft`), then 0028 (the rollback function and the reason column; no grants). With this release administrator
   sessions become 2 h idle / 12 h absolute, existing ones included. Activation is a separate approval:
   "S3: activation prerequisites".

## An approval holds until the action is finished (migrations 0139 and 0140)

**Two migrations.** 0139 changes nothing that anybody can notice: it only puts six of the functions under the payment
verifier's watch, with the text and the rights they have. 0140 has the changes described here.

**What it does.** `stepup_consume` holds the approval, passkey and session it checked until the caller's transaction ends.

**One order for everybody** (one transaction, from first to last):

1. the accounts, in id order: the caller's (shared), and those that are changed (`FOR NO KEY UPDATE`; `FOR UPDATE` only
   for a new address, which is a unique key)
2. the approval (`stepup_grants`, for update)
3. the approval's own passkey (shared)
4. the approval's own session (shared)
5. the creator (`FOR NO KEY UPDATE`, so that linking an account to it never waits)
6. every other row or advisory lock

- **Each check is a new statement after its lock.** It sees everything committed before the lock was granted.
- **`stepup_consume` takes the approval before the caller's account.** That is safe: an approval belongs to one action,
  so only the same action sent twice competes for it, in the same order.
- **A new action keeps this order.**

**Operations that meet.** `backend/tests/stepup/test_authorization_locks_db.py` runs both sides of each pair (11: also
`tests/test_maintenance.py`).

| Pair | Operations | What orders them |
|---|---|---|
| 1, 2 | Two administrators end each other's sessions, or change each other | Both accounts in id order first |
| 3 | Two account changes read the list of administrators | The same order |
| 4 | Somebody is promoted between the reading of that list and the locks | Only administrators already locked count (see below) |
| 5 | An owner transfer, and an action with a passkey on that creator by its old or new owner | The transfer takes the accounts first and compares the owner again under the creator's lock |
| 6 | The same transfer, and that administrator renames the creator | The rename spends its approval first; name and limit are asked again under the lock |
| 7 | The same transfer, and that administrator suspends, restricts or invites | `kyc_change_creator_status`, `kyc_restrict_creator` and `onboarding_issue_invite` lock the account first |
| 8 | The same transfer, and that administrator changes soundboard access or assigns an owner without an approval | The account first: by the record of the change, or directly |
| 9 | An administrator's account is linked to a creator which that administrator changes | The creator's lock lets the link's foreign key check pass |
| 10 | The operator approves a passkey and recovers the same administrator | `stepup_approve_credential` locks the account first |
| 11 | The daily clean-up deletes long-ended sessions while that account's sessions are ended | The clean-up skips a session that is held; the next run deletes it |
| 12 | The clean-up deletes long-expired links while that account changes | The change marks only links that have not expired |

- **The last administrator (pair 4), a deliberate refusal.** Somebody who becomes an administrator in that instant is not
  counted. The change is then refused as if it removed the last administrator. Nothing is changed, and the same request
  succeeds when it is repeated.
- **A rename that finds the same name, the used-up limit or another old name under the lock** is rolled back. Its
  approval is not spent.

**Signing out can take longer, or fail.** While an action of the same person runs, their sign-out waits. After 15 seconds
(`statement_timeout` of the API's roles) it stops with 503 and "You are still signed in, because another action of yours had
not finished." The session is still live and the cookie stays. A sign-out is never reported as done when it was not.
When an administrator ends another account's sessions and that waits too long, the answer is 503 with the code
`sessions_busy`: no session was ended and nothing was recorded. An account change, a change of the address, an
owner transfer, a first owner, a new creator, the soundboard switch and a creator's status change answer 503 with the
code `change_busy`: nothing was changed or recorded, and the approval is not spent. So do an administrator's decision or
note on an application, and sending or withdrawing an invitation. The automatic invitation tries again in its next pass instead.

**Which one wins.**

| First | Then the other |
|---|---|
| Passkey withdrawn, signed out, account switched off, role removed or recovery | The action waits, and is refused with `credential_revoked`, `session_invalid` or `not_admin` |
| The action | The withdrawal waits until the action is committed or rolled back |

- **No substitute.** Only the passkey and the session that the approval names count, also when the administrator has
  others.
- **A refusal writes nothing.** The approval stays unspent; whether it can still be used depends on its own rules.
- **There is no automatic retry.**

**Expiry.** At `expires_at` it is over (`expires_at <= clock_timestamp()`), by the real time and not the start of the
transaction. The same rule holds in `stepup_consume`, `admin_account_record`, `stepup_session_aal`, the two guards, the
session check of every request (`app.auth.repository`) and the verifier (`app.stepup.verifier`: session and challenge). It
is asked again after the locks, so time spent waiting counts. No duration changed. `consumed_at`, `used_at` and
`created_at` are still the transaction's start: other functions recognise their own transaction by them.

**Isolation.** `stepup_consume` and `admin_account_record` refuse REPEATABLE READ and SERIALIZABLE. Before a deployment,
`SHOW default_transaction_isolation` as each runtime role must say
`read committed`.

**Database and API belong to one release:** deploy both together.

This change does not claim complete protection against concurrent changes; the documented limits are in the internal
design record.
