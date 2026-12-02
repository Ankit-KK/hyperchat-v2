# Backend readiness plan (after the DEV rehearsal)

**Status:** a plan for review. Nothing here has been run beyond the read-only checks it cites; every step marked
**[APPROVAL]** needs the owner's explicit approval at the time it runs. Original basis (2026-10-25, superseded by "Current state" below): `main` after #99, DEV on release
`c2fe883be71d` at 0028 (Phase E passed 2026-10-25), production on `940137070657` at 0009.

**Update 2026-10-25, 16:32 UTC:** DEV runs release **`a9b9486efd86`**, deployed application-only with no migration
(section 4, "DEV deployment of `a9b9486`"). Production is unchanged.

**Current state (as of 2026-11-25, from records outside the repo; re-verify before the next DEV window):** `main` is
`a98eb13` (#144), head `0035`. DEV code release `b8c1596466f6` at `0035`, deployed in the PAY-15 stage 6b window on
2026-11-24 (closure record `D:\tmp\pay15-6b-window-20261124\PAY15-6B-WINDOW-CLOSURE.md`, sha256 `cda6bf3f…`). Production
is unchanged at `940137070657`, 0009.

**Note 2026-11-25:** migrations 0030–0035 are on DEV since 2026-11-24, so every migration on `main` has run on DEV.
DEV payment accounting is active since 2026-11-24 18:20Z (stage 6d record `D:\tmp\pay15-6d-run-20261124\PAY15-6D-RESULT.md`,
`5adc652a…`) with a 7-day soak to 2026-12-01. The open item is now the **production deployment of 0010–0035** (§5), after
the soak and the PAY-15 go decision. Backups: DEV off-site to a separate-account R2 bucket since 2026-11-23 with Discord
failure alerting (2026-11-24, evidence `D:\tmp\hyperchat-offsite-dev-c2-evidence-20261124`); restore drills on a separate
host PASSED for a 0029 set (gate R rev 3, 2026-11-24 19:11Z, `D:\tmp\hyperchat-gateR-oracle-r3-20261125`) and a 0035
set (FU-4, 2026-11-25 06:14Z, `D:\tmp\hyperchat-restore0035-oracle-r2-20261125-run\FU4-PASS-20261125T0614Z.md`);
production still has no off-site copy (interim C3). Details per row in
[`docs/backend-completion-checklist.md`](../backend-completion-checklist.md).

## 1. Code complete is not verified end to end
| Area | Code and CI | Verified end to end on DEV | Needed before production |
|---|---|---|---|
| Migrations 0020–0028, roles, grants, guards | yes | yes (Phases C–E) | the production migration (§5) |
| Authentication, sessions, CSRF, admin boundary | yes | yes (E1 suites) | — |
| Admin step-up (passkeys), S1–S3 | yes (CI incl. enforcement `active`) | only `draft` (no verifier, nothing enrolled) | verifier install, enrollment, activation (§5) |
| KYC (Didit) | yes | read-only paths only | Didit sandbox, then live [APPROVAL] |
| Payments (Razorpay) | yes | validation and refusals only; no order, no payment | §4 |
| Payment health (D7) | yes | CLI installed; the probe was BLOCKED | §4 |
| Email (Resend), five categories (#105, #106) | yes (merged at `a9b9486`) | DEV: five keys installed; **onboarding active**, and onboarding **email delivery verified** (one message, 2026-10-26). Not verified: the full invitation workflow and password reset (authentication inactive) | §4 |
| Uploads and storage (R2), upload cleanup (D9) | yes | BLOCKED (R2 writes not approved) | `HYPERCHAT_SMOKE_R2=1` run [APPROVAL] |
| TTS, transcription, bots, Google sign-in | yes | not configured | per product scope |
| Backups and restore checks | yes | yes (DEV: off-site to R2 since 2026-11-23, Discord alerting, restore drills of a 0029 and a 0035 set passed on a separate host 2026-11-24/25) | A3 install and off-site (C1) on production (§5) |
| Rollback (Phase F) | yes (fail-closed, #98) | control flow only (harness); not run on a real cluster | §3 rehearsal [APPROVAL] |

## 2. Restrict access to `hyperchat_restore_test` (DEV cluster only)
**Findings (read-only, 2026-10-25):**
- **ACL:** `{=Tc/postgres,postgres=CTc/postgres,hyperchat=c/postgres}`. `PUBLIC` holds CONNECT and TEMP, so all eight DEV login roles can connect.
- **Two paths from the API's OS user `hyperchat`:**
  - as `hyperchat_app` through the HyperChat peer map;
  - as role `hyperchat` through the generic `local all all peer` rule.
- **What a connected non-superuser can do:**
  - SELECT no table at all;
  - read the catalog, including the source of the 217 non-system functions (5 contain secret-like words; contents not read);
  - EXECUTE 49 functions, none of them `SECURITY DEFINER`;
  - create temporary objects.
- **Who depends on it:**
  - **The ETL** (`database/etl/rehearsal.py`) needs a read-only session on it. Because no non-superuser can read its tables, a working ETL source can only have been `postgres`.
  - **Nothing else found:** no cron entry or unit names it, no `.pgpass` exists, role `hyperchat` has no password and no pg_ident line, and its only grant is this CONNECT.
  - **Usage can't be attributed:** `log_connections` is off, and the `pg_stat_database` counters move with our own read-only checks.

**Plan (each step separately approved; fail-closed; DEV cluster `15/restoretest` only):**

| Step | What | Gate / expected result |
|---|---|---|
| R0 read-only | ACL exactly as recorded; no session on the database; every non-superuser login role has 0 SELECT on its tables; `hyperchat` attributes as recorded | any difference is a STOP |
| R1 [APPROVAL] (optional) | `ALTER SYSTEM SET log_connections = on` + reload for a few days, to see any client by name | reverse with `ALTER SYSTEM RESET log_connections` + reload |
| R2 [APPROVAL] | one transaction: `REVOKE CONNECT, TEMPORARY ON DATABASE hyperchat_restore_test FROM PUBLIC`, then check the ACL is exactly `{postgres=CTc/postgres,hyperchat=c/postgres}` before `COMMIT` | otherwise ROLLBACK |
| R3 verify | `has_database_privilege(<each runtime role>, 'hyperchat_restore_test', 'CONNECT')` false; DEV API healthy; isolation audit OK; `hyperchat_dev` unaffected | |
| R2b [APPROVAL] (audit N7, proposed) | one transaction: `REVOKE CONNECT, TEMPORARY ON DATABASE hyperchat_restore_test FROM hyperchat`, then `COMMIT` only if no non-superuser login role but `hyperchat_migrator` can CONNECT (the isolation audit's own rule). Role `hyperchat` keeps LOGIN; the ETL source must run as `postgres`, read-only (below) | otherwise ROLLBACK; reverse with `GRANT CONNECT ON DATABASE hyperchat_restore_test TO hyperchat` |
| R4 [APPROVAL] | `ALTER ROLE hyperchat NOLOGIN` (closes the peer path); an ETL run uses `postgres` read-only, or a dedicated reader role no service user can reach | reverse with `ALTER ROLE hyperchat LOGIN` |

**Script (security audit run-4):** `deploy/postgres/narrow_database_acl.sh 5433 hyperchat_restore_test` runs R0
read-only; `--apply-r2`, `--apply-r2b` and `--apply-r4` are the approved steps, each printing its undo. The runtime
roles it checks are read from `roles.sql` beside it (its copied list had lost `hyperchat_payrecovery`).
- **R2:** one transaction, committed only if no runtime role can still connect.
- **R2b (audit N7):** one transaction, committed only if no non-superuser login role but the migrator can still
  connect. Run after R2 (before it, the gate fails and nothing changes). Rehearsed end to end on a throwaway
  15/restoretest cluster by `tests/e2e/narrow_database_acl_check.sh`.
- **Isolation audit:** `deploy/check_isolation.sh` fails while any non-superuser login role (the HyperChat roles and
  legacy roles such as `hyperchat`, which the service OS user reaches through the generic peer rule) can CONNECT to a
  database other than its environment's own; only `hyperchat_migrator` is exempt. On DEV it fails until R2 and then
  R2b (or R4) are applied (security audit run-5, finding 4.2: before this change it reported OK with the `hyperchat` path open,
  so R3's "isolation audit OK" did not cover that path). There is no exception for the ETL source: see "R4 vs the ETL".
- **R2 vs the ETL:** R2 keeps role `hyperchat`'s explicit CONNECT, so it never breaks an ETL source that uses that
  role or `postgres`.
- **N7, proposed fix: R2b rather than R4.** Gate V (2026-12-01 16:50Z) recorded 64 OK and 1 FAIL: `hyperchat` could
  connect to `hyperchat_restore_test`. R2b closes exactly that path with one REVOKE on one database. It leaves the
  legacy role's LOGIN alone, and with it anything else that role still does on the cluster. R4 disables the role
  everywhere, which stays available if the owner prefers it. Either way, the ETL source must not log in as
  `hyperchat`. `etl.rehearsal` already refuses a source that is not the read-only `hyperchat_restore_test`, so the
  source DSN becomes, as root on the server:
  `host=/var/run/postgresql port=5433 dbname=hyperchat_restore_test user=postgres options='-c default_transaction_read_only=on'`.
- **R4 vs the ETL:** R4 does break an ETL source that logs in as `hyperchat`. Before R4, the source DSN must use
  `postgres` with `default_transaction_read_only=on`, or a dedicated reader role that no service user can reach.

The undo for R2 is `GRANT CONNECT, TEMPORARY ON DATABASE hyperchat_restore_test TO PUBLIC`. Production's cluster has no
`hyperchat_restore_test`, and its `hyperchat` database already lists named roles only.

## 3. Disposable rollback rehearsal (F3–F4 on a scratch cluster)
**Feasibility:** possible once #101 is merged, and only for F3–F4.
- **With #101:** every Phase F database call reaches the cluster named by `DEV_PGHOST` / `DEV_PGPORT`.
- **Before #101:** `restore_into_new`'s `pg_restore -p 5433` could not be redirected, because `sudo` drops `PGHOST`.
- **F1, F2, F5 and F6 never run here:** they act on the DEV units and the release link.

**Design [APPROVAL]:** on the VPS, as root, because the sets hold real legacy data and must not leave the server:
1. Create a PostgreSQL 15 scratch cluster as `postgres` under `/tmp/hc-frehearsal-<random>`. It listens on its own socket in that directory (`listen_addresses=''`, a free port above 50000) and is deleted afterwards, as `restore_check --scratch` does.
2. Load `roles.sql` from the pinned staging copy.
3. Restore the Phase E set as the scratch `hyperchat_dev` (the "failed" 0028 database).
4. In a separate shell with a scratch `ST`, set `DEV_PGHOST=/tmp/hc-frehearsal-<random>` and `DEV_PGPORT=<port>`, and override `services_stopped` to return 0. Then run the verbatim `restore_into_new`, `swap_names`, and on an injected partial swap `retry_rename2` / `undo_rename1`.

**Guards, checked before any write:**
- `DEV_PGHOST` is under `/tmp/hc-frehearsal-`, not `/var/run/postgresql`, and `DEV_PGPORT` is not 5432 or 5433;
- `SHOW data_directory` on the target is inside that scratch directory;
- `SELECT system_identifier FROM pg_control_system()` differs from both live clusters' identifiers, recorded read-only beforehand;
- `ST` is not `/root/rehearsal-dev`, so the Phase E and Phase F markers there are never touched.

**What it proves beyond the local test:** that PostgreSQL 15 restores the real Phase B set, and the real renames and grants.

Locally (#101) the same functions already ran against a real PostgreSQL 16 throwaway cluster.

## 4. P0 integration testing (DEV, test mode)
| Check | Credentials | On DEV now | Approvals |
|---|---|---|---|
| D7 payment health: `python -m app.cli --env-file /etc/hyperchat/api.env payment-health` and the admin result | Razorpay test key id, secret, webhook secret | **set**, key mode `test` | one Razorpay API call (`GET /payments?count=1`) |
| Checkout / order creation | the same | set | creating test-mode orders |
| PAY-7: a real test payment, status poll and confirm, webhook | the same, plus a test payment through Razorpay's test checkout | set | an owner-run test payment; the webhook URL in the Razorpay **test** dashboard pointing at the DEV API |
| Email: reset and invite delivery | per category: `HYPERCHAT_EMAIL_<CATEGORY>_FROM`, `_VERIFIED_DOMAIN`, `_RESEND_API_KEY` (one domain-restricted key each); `HYPERCHAT_EMAIL_ACTIVE_CATEGORIES`; `HYPERCHAT_EMAIL_BACKEND=resend` | **set** (all five keys; `HYPERCHAT_EMAIL_BACKEND=resend`, `HYPERCHAT_EMAIL_ACTIVE_CATEGORIES=onboarding`) | Step 4 (authentication activation and reset delivery) needs separate approval; the invitation workflow needs a usable DEV admin (below) |

**Email status (2026-10-25):**
- **Code:** merged (`a9b9486`) and deployed on DEV (release `a9b9486efd86`). Production still runs `940137070657`.
  - five independently configured categories, all off by default;
  - fixed routing: invitations, admin-role included, → onboarding; password reset → authentication;
  - no cross-category fallback;
  - startup refuses mismatched senders or domains, missing or shared keys, and any active category in production;
  - a 2xx is always success;
  - logs carry no recipient identifier;
  - F1 fixed (#105): an unconfirmed invitation send answers a neutral 502 and its link is revoked.
- **Resend:** all five DEV domains (`*.quicktestspace.site`) are verified, each with its own key.
  - **DEV:** all five keys are installed and **onboarding is the only active category** (since 2026-10-26).
  - **Production:** nothing installed or active.

**Email readiness checklist:**

| Step | What | Status |
|---|---|---|
| 1 | DEV application deployment (`a9b9486efd86`) | **COMPLETE** (2026-10-25, 16:32 UTC; results below) |
| 2 | Secure Resend credential installation (`docs/operations/email-category-keys.md` steps 1–6) | **COMPLETE** (2026-10-26; results below) |
| 3 | Onboarding email activation and delivery testing | **PASSED** (2026-10-26). Onboarding **email delivery** is verified; the account-invitation workflow is **not** tested end to end (below) |
| 4 | Authentication email activation and delivery testing | **NOT STARTED**: needs separate owner approval |

**DEV deployment of `a9b9486` (2026-10-25, 16:32 UTC; verified):**
- **Releases:** previous `c2fe883be71d`, new `a9b9486efd86`.
- **Type:** application-only, using `deploy/README.md` "Deploy a commit" steps 1–3 and 5, gated the way rehearsal A2 and D4 were.
- **No migration:**
  - the release's newest migration is 0028;
  - the DEV head is **0028**, unchanged;
  - `requirements.txt` and the installed dependencies are identical to `c2fe883`.
- **Release checks:**
  - the archive matched its pinned SHA-256;
  - the tree matched its fingerprint (339 files);
  - files are `root:hyperchat`, with no group write and no access for others;
  - there is no bytecode;
  - the service user imported it successfully;
  - `pip check` passed.
- **Services:**
  - **`hyperchat-api` and `hyperchat-worker`:** restarted, active and healthy.
  - **Restart monitoring:** passed. The main PIDs and restart counts were unchanged over 30 s.
  - **`hyperchat-cleanup.timer`:** active.
- **Health:**
  - **Local `/health`:** `ok`, database `ok`, release `a9b9486efd86`.
  - **Public `/health`:** HTTP 200, status `ok`, database `ok`. The public answer omits the release by design (security audit F5).
- **Non-destructive checks:**
  - `GET /api/v1/public/config` → 200;
  - unauthenticated `GET /api/v1/auth/session` → 401;
  - unauthenticated `GET /api/v1/admin/users` → 401;
  - unauthenticated `POST /api/v1/auth/invites` → 401, with no row created;
  - no ERROR, CRITICAL or traceback in the API or worker logs since the switch;
  - KYC enforcement `draft|0`, MFA enforcement `draft`;
  - the DEV isolation audit is identical to before (23 OK).
- **Email:**
  - **`HYPERCHAT_EMAIL_BACKEND`:** `disabled`.
  - **Active categories:** none. The running API's startup log reports `email_backend=disabled`, `email_categories={}`.
  - **Resend credentials:** not installed; there are no category variables in `api.env`.
- **`api.env`:** unchanged (owner, mode `root:hyperchat 0600`, mtime, size and content hash all compared).
- **Production unchanged:**
  - release `940137070657`, alembic 0009;
  - units, states, PID and restart count identical;
  - `api.env` identical;
  - `/health` ok;
  - its isolation audit identical.
- **Rollback:** not required. The previous release `/opt/hyperchat/releases/c2fe883be71d` is kept. The application-only rollback is to point `current` back to it and restart the API and worker; the database is never touched.
- **Record (root-only):** `/root/deploy-dev-a9b9486/` holds the before-snapshots, the pinned archive and the step markers.
**Step 2: Resend credential installation (2026-10-26; verified):**
- **Procedure:** the owner entered the five category-specific, domain-restricted keys at hidden prompts, using `install_email_keys` from the merged runbook (`docs/operations/email-category-keys.md` at `ad3f7e2`, including the #110 memfd fix). The functions file was staged root-only and checked against its SHA-256 (`656246d6…`).
- **Preflight:** 38 checks passed, among them:
  - health and release, email disabled;
  - no stale candidate;
  - no shell tracing, keystroke audit or terminal recorder;
  - no concurrent writer;
  - protected files pinned;
  - the memfd validator exercised with synthetic values.
- **Post-installation: 20 checks passed.**
  - **Variables:** all 15 category variables are present exactly once, and the five keys are distinct and Resend-shaped. Key values were never displayed.
  - **Validation:** all five categories pass the application's own startup validation, run as `hyperchat` with an empty environment.
  - **`api.env`:** still `root:hyperchat 600`. It equals the previous content plus exactly the 15 category lines; the backend stayed `disabled` with no active category.
  - **Leftovers:** no candidate file.
  - **Protected files:** `api.env.before-C` and the Batch B files are unchanged.
  - **Services:** not restarted.
  - **Production:** unchanged.
- **Rollback copy:** `/root/api.env.before-email-keys.20261026T070154.588123Z.278907` (root 0600). Kept until the owner removes it.

**Step 3: onboarding activation and delivery (2026-10-26; passed):**
- **Activation:**
  - **The change:** exactly two lines in `api.env`, `HYPERCHAT_EMAIL_BACKEND=resend` and `HYPERCHAT_EMAIL_ACTIVE_CATEGORIES=onboarding`. The candidate was validated in memory first, and the write was atomic, with owner and mode kept.
  - **The restart:** `hyperchat-api` only, once.
  - **The startup log** shows only `{"onboarding": "onboarding.quicktestspace.site"}`.
  - **Unaffected:** the worker was not restarted, the database stayed at 0028, and the logs have no errors and no key-shaped strings.
  - **Production:** unchanged.
  - **Rollback (tested):** set the backend back to `disabled`, remove the `ACTIVE_CATEGORIES` line, and restart the API.
- **Delivery test:** exactly one message, sent on 2026-10-26 at 07:36:15 UTC.
  - **Path:** the application's own send path (`sender_from_settings` → `CategorySender` → the onboarding `ResendSender`), using the installed onboarding key and sender `no-reply@onboarding.quicktestspace.site`.
  - **Recipient:** the owner-approved address only, hard-coded in a reviewed, hash-pinned script (`/root/email-keys-install/delivery_check.py` and `delivery_wrapper.sh`). The test link was a deliberately invalid placeholder token.
  - **Result:** Resend accepted the message with HTTP 200. Provider message ID: `01a17723-7ac2-73be-a5ed-9a4fc94dd278`. The owner confirmed receipt in Gmail.
  - **The single-send marker** (`/root/email-keys-install/delivery-check-sent`) is retained, so no retry is possible.
  - **Nothing else changed:** no invitation and no user account were created, no other category was activated, and production is unchanged.
- **What is verified, and what is not:**
  - **Verified:** onboarding **email delivery** (configuration, routing, key, sender domain, Resend acceptance and inbox receipt).
  - **Not verified:** the **account-invitation workflow end to end**: an admin creating an invitation through `POST /auth/invites`, the emailed link, and acceptance.
  - **Why it wasn't run:** DEV has no usable admin sign-in (below). The approved test sent the invitation template with a placeholder link and created no invitation.

**DEV admin sign-in: currently unusable (needs a separate readiness decision).** A read-only check (2026-10-26) found:
- DEV has two active admin accounts;
- **neither has a password or a linked Google identity**;
- Google sign-in is not configured on DEV.

Admin-only DEV flows can't be exercised until the owner decides how a DEV administrator should sign in: the invitation workflow, the admin API, and the step-up (passkey) enrollment. This document does not propose creating or resetting an admin account.

**Step 4: not started.** Authentication email activation and password-reset delivery need separate owner approval.

- **Not implemented** (P1/P2, `docs/email-architecture-proposal.md` §6): the reset retry, the domain-check CLI, delivery records and any new email trigger.
- **Before relying on the opt-in check:** the #103 delivery check (`tests/e2e/smoke_integrations.py`) still reads the legacy `HYPERCHAT_RESEND_API_KEY` / `HYPERCHAT_EMAIL_FROM`, not the onboarding category settings. Moving it onto the category settings is a small code follow-up; until then, prove delivery through the activation step in the key runbook.

**How:**
- **Opt-in since #103:** without the opt-in variables, the smoke suite still reports these checks BLOCKED.
- **Proposed opt-in sections** (a test-only PR, then a runbook phase), modelled on `HYPERCHAT_SMOKE_R2`:
  - `HYPERCHAT_SMOKE_RAZORPAY=1` runs the D7 probe and creates a test-mode order. It refuses `rzp_live_` keys; the app's settings already refuse live keys outside production.
  - `HYPERCHAT_SMOKE_EMAIL_TO=<owner inbox>` sends one reset and one invite to that inbox only, never to `.invalid` synthetic addresses.
- **PAY-7 stays owner-run:** a test payment needs Razorpay's checkout, which needs a client (the frontend, or a minimal test page). Its webhook is then checked server-side (signature, idempotency, the donation's status).
- **Production keys are separate:** live Razorpay keys, the production Resend domain and the production webhook URL are configured only at cutover.

## 5. Production migration and cutover prerequisites
Production runs `940137070657` at **0009**, with the old `pg_hba` / `pg_ident`, no lifecycle, auth or stepup roles, no witness, no verifier, and no Razorpay keys. In order, each step **[APPROVAL]**:
1. **Production backup install (A3):** the fixed backup script, its units and a production KYC witness. Then one production backup and a scratch `restore_check` with `--roles-sql` (docs/backup-recovery.md).
2. **A production migration runbook, 0010 → 0035,** modelled on the DEV rehearsal (0030–0035 are on DEV since 2026-11-24; they enter it after the PAY-15 soak and go decision; see the PAY-15 row of the checklist). Production is on PostgreSQL 17 and starts at 0009, so it needs its own revisions list, baseline, gates and rollback (a Phase F equivalent against the A3 backup).
3. **Roles and authentication rules** on `17/hyperchat`: `roles.sql`, `setup_cluster.sh`, the production `pg_ident` lines; `check_isolation.sh prod` passes.
4. **Release build and switch** of the target commit, as in Phase D.
5. **Step-up verifier** (docs/admin-stepup.md "Deployment sequence" 4–6): install the `hyperchat-prod-stepup` unit and OS user, set `HYPERCHAT_STEPUP_SOCKET`, enroll two passkeys per administrator, operator approval, `readiness` = ready, then activation through the operator tool only.
6. **D1 hosted Supabase rehearsal** (docs/operations/d1-auth-freeze/hosted-rehearsal.md, gates G1–G6): the freeze and importer against a disposable hosted project, before any data cutover.
7. **Cutover:** the legacy freeze, the import into production, live Razorpay and Resend configuration, Didit live, then the frontend switch.

## 6. Prioritized next steps
| # | Item | Kind |
|---|---|---|
| 1 | Review and merge #100 (restore_check early error) and #101 (redirectable F3–F4) | code / docs review |
| 2 | D7 payment-health probe and test-mode order on DEV | [APPROVAL] (credentials already present) |
| 3 | Email: DEV deploy, key installation and onboarding activation **done**, with onboarding delivery verified (2026-10-25/26). Next: Step 4, authentication activation with one owner-inbox reset send; a decision on DEV admin sign-in, so the invitation workflow can be tested end to end | [APPROVAL] at each step |
| 4 | `hyperchat_restore_test` R0 → R2 → R2b (audit N7; or R4) | [APPROVAL] |
| 5 | Opt-in smoke sections for Razorpay and email: merged (#103); move the email check onto the onboarding category settings | code |
| 6 | Disposable F3–F4 rehearsal on the VPS | [APPROVAL] |
| 7 | Production A3 backup install and off-site (C1); production migration runbook 0010 → 0035 (after the PAY-15 soak, 2026-12-01) | [APPROVAL] / docs |
| 8 | Step-up verifier on DEV, then production; enrollment; activation | [APPROVAL] |
| 9 | Didit sandbox; R2 run (`HYPERCHAT_SMOKE_R2=1`); D1 hosted rehearsal | [APPROVAL] |
| 10 | PAY-7 test payment (needs a client) | owner-run |

The backend is **code-complete for the launch scope** above. It is **not yet production-ready**: payments, email,
step-up enforcement, KYC and the production migration are implemented but not verified end to end.
