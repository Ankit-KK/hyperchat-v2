# Cross-component tests

Unit and integration tests live next to the code they test:
- `backend/tests/` - FastAPI app, authentication, security building blocks, public and dashboard APIs
- `database/tests/` - Alembic migrations, role privileges, ETL mapping rules

This directory holds checks that span components or run against a deployed environment.
CI (`.github/workflows/ci.yml`) runs the backend and database suites; `.github/scripts/setup-test-db.sh`
prepares the throwaway PostgreSQL it uses.

| Path | What it checks |
|---|---|
| `e2e/nginx_ratelimit_check.sh` | the public-API rate-limit snippets in a throwaway local nginx (burst, JSON 429, recovery, other paths unaffected) and a syntax check of the site files; fully isolated in a temp directory (pid, logs, all temp paths) and fails if the host nginx's state directories change owner/mode (CI also proves this on the Ubuntu 26.04 nginx build) |
| `e2e/smoke_auth.py` | a deployed API over public HTTPS: login, cookie flags, CSRF/Origin enforcement, session revocation, forgot-password, disabled Google, CORS, no secrets in the service journal |
| `e2e/smoke_dev_backend.py` | the whole deployed DEV backend over public HTTPS: platform (health, release, units, migration head, 0016/0017 schema and privileges), auth lifecycles and throttles, admin/invites/onboarding, role authorization, dashboard and moderation, worker jobs, realtime, OBS, public APIs, payment refusals without provider calls, the Custom Soundboard terms gate (D3), the ClipWave partner API with a synthetic DEV-only key (D4), the one-Razorpay-account model without any Razorpay call (D6), the payment-health route, auth and CLI without probing (D7), bots disabled, no secrets in the logs, verified cleanup; lists the checks it cannot run as BLOCKED (including a D3/D4/D6/D7 section the deployed release does not have yet) |
| `e2e/smoke_integrations.py` | opt-in checks of the integrations the DEV suite reports BLOCKED: the Razorpay D7 credential probe and one test-mode order (`rzp_test_` keys only), and one delivery-check email to an exactly allowlisted address from the approved DEV sender; every check is off by default (no settings read, no network call without an opt-in), only the approved DEV settings file is read, and the output never carries a key id, a secret or the full recipient |

`e2e/smoke_auth.py` runs on the DEV host; it creates one synthetic per-run account `devsmoke-<hex>@authtest.invalid`
in the target database and removes it afterwards. It expects the secure default `SameSite=Lax` (override with
`HYPERCHAT_SMOKE_SAMESITE`). It signs in from the session-tier origin `HYPERCHAT_SMOKE_ORIGIN`.

Origins (both suites): `HYPERCHAT_SMOKE_ORIGIN` is the session-tier origin (sign-in and credentialed writes),
`HYPERCHAT_SMOKE_ADMIN_ORIGIN` the admin-tier origin (the admin session and `/api/v1/admin/*`, `/auth/mfa/*`
probes) and `HYPERCHAT_SMOKE_DONOR_ORIGIN` the donor-tier origin (public donor POSTs). The admin and donor origins
default to the session origin. When they differ, `smoke_dev_backend.py` also checks that an admin sign-in from the
session origin and a donor POST from a non-donor origin are refused.

Run journal and recovery (both suites): both suites and `--recover` take one non-blocking host lock in
`HYPERCHAT_SMOKE_JOURNAL_DIR` (default `/var/lib/hyperchat-smoke`, 0700 directory, 0600 files), so two runs never
overlap. Before its first write a run records its exact tag, boot id and process start time in a journal there. A
run refuses to start (exit 2) while an earlier run of the same suite is running, dirty or interrupted, or while any
journal is unreadable, malformed or has the wrong owner or mode (fail closed). `--recover` resolves the run's exact
rows (exact synthetic form, created after its start, each journaled value verified) and deletes them by id, slug or
address lists only. Before the first delete the resolved identities are written to the journal, so an interrupted
cleanup stays recoverable. It deletes nothing and reports when ownership or dependencies are ambiguous (a non-run
owner, a non-run creator, an older row, or a payout/ledger/KYC/evidence reference). Synthetic donations are deleted
in one transaction that locks the table, re-verifies each row and restores the credit guard trigger even on failure.
The `authority_changed` system alerts are kept as audit evidence.

Rate limits: per-account counters of the run's synthetic addresses are deleted by exact key. Shared client-address
counters (`ip:<addr>`) are never deleted; between throttle segments `smoke_dev_backend.py` gives back only the
sign-ins it counted itself, capped by the counter's growth and only within the same window. Before its first
sign-in segment it refuses (exit 2) if the address lacks the headroom a run needs.

`e2e/smoke_dev_backend.py` also runs on the VPS, as root, from a checkout at the deployed commit:
```
/opt/hyperchat/current/venv/bin/python tests/e2e/smoke_dev_backend.py
```
It refuses to start (exit 2) unless the local API reports `environment: development`, the database is not
`hyperchat` or `hyperchat_restore_test`, and DEV bots are disabled. It seeds synthetic rows directly
(users `@authtest.invalid`, creators `authtest-sm<hex><a|b|c>`, orders `authtest-*`), deletes them at the
end, even after a failure, and fails if any are left (rate limits as described above). It never creates a Razorpay order, writes to R2, sends email,
calls a TTS or transcription provider, or enables bots. Those checks print as `BLOCKED` with what unblocks
them, and do not fail the run. The one outbound effect is that approving a synthetic donation makes the
worker publish realtime events to the DEV Pusher app. A run takes about two minutes, mostly waiting for the
worker. Exit 0 means every runnable check passed, 1 means a check failed. Safe to repeat.

`e2e/smoke_integrations.py` runs on the VPS from a checkout, with the release's venv, and only after the owner
approves each check (they reach Razorpay and Resend):
```
HYPERCHAT_SMOKE_RAZORPAY=1 /opt/hyperchat/current/venv/bin/python tests/e2e/smoke_integrations.py
HYPERCHAT_SMOKE_RAZORPAY=1 HYPERCHAT_SMOKE_RAZORPAY_ORDER=1 /opt/hyperchat/current/venv/bin/python tests/e2e/smoke_integrations.py
HYPERCHAT_SMOKE_EMAIL_TO=you@example.org HYPERCHAT_SMOKE_EMAIL_ALLOW=you@example.org /opt/hyperchat/current/venv/bin/python tests/e2e/smoke_integrations.py
```
- **Off by default:** with no opt-in variable it reads no settings and makes no network call.
- **Settings:**
  - It reads only the DEV API's `/etc/hyperchat/api.env`, by its canonical path: no symlink or alias, a regular file not writable by group or others.
  - `HYPERCHAT_SMOKE_ENV_FILE` may only name that file.
  - Any other `HYPERCHAT_*` variable in the shell is refused, because it would override the file. So are unknown `HYPERCHAT_SMOKE_*` variables and flag values other than `1`.
  - The settings must say `development`, and a configured Razorpay key must be a test key, even when only the email check runs.
- **Razorpay:** a key that isn't `rzp_test_` is refused before any call. The order is INR 1.00 with receipt `authtest-int-<tag>`, in test mode.
- **Email:**
  - sent only to an address listed exactly in `HYPERCHAT_SMOKE_EMAIL_ALLOW`, never to a reserved or synthetic domain;
  - only with `HYPERCHAT_EMAIL_BACKEND=resend` and a key;
  - only from the approved DEV sender `no-reply@onboarding.quicktestspace.site` (`HYPERCHAT_EMAIL_FROM`, a display name allowed).
- **Evidence:**
  - Each line shows the key mode, the order id and amount, the masked recipient and the run tag.
  - Provider errors appear only as a reason code or an exception type, and a settings error only as its type.
  - A line that would contain a key id, a secret or the full recipient is withheld and fails the run.
- **Exit codes:** 0 when every enabled check passed (skipped checks are fine); 1 on a FAIL or REFUSED.
