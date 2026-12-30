# Legacy → V2 launch cutover (fresh start)

**Status: runbook only. Nothing here has run against production, DEV, Supabase or the legacy database.** Every step
needs the owner's approval for that window. Owner decisions of 2026-11-27 (binding):

1. **Fresh start.** Only database data migrates: creators, donations, donor totals, settings, moderators, users and
   their links.
2. **No legacy OBS tokens or URLs.** The ETL skips `obs_tokens`; streamers create new tokens at launch.
3. **Passwords are imported** at cutover with the approved D1 importer (`database/etl/auth_hash_import.py`, policy in
   `docs/backend-completion-checklist.md` D1). No real hashes in DEV.
4. **Files:** only each creator's profile picture (`brand_logo_url`) and background (`background_url`) are carried
   over (`docs/operations/legacy-asset-migration-plan.md`). Voice messages, donation media and soundboard files are
   not.

## What the ETL loads (head 0039)

`database/etl/rehearsal.py` loads one read-only snapshot of the restored legacy database into a **fresh** database at
head, in one transaction, then runs `database/etl/reconcile.py` and the PAY-15 verifier. Exit 0 only if every check
passes.

| Target | Source | Disposition |
|---|---|---|
| `users` | `auth_users` (+ `admin_emails` → `role = 'admin'`) | copied; `password_hash` NULL (step 4). **`admin` only from `admin_emails`** (NV3-2): a legacy `role = 'admin'` outside that list loads as `user`; the reconciliation counts the demotions and requires the V2 admins to equal the `admin_emails` accounts. Supabase-deleted / banned accounts are deactivated in step 4 (NV3-3) |
| `streamers` | `streamers` | copied; `razorpay_account` from the key-name pair; `kyc_track = 'legacy'`, `kyc_baseline_owner_id = user_id` (0020); an **active creator without an owner loads `pending`** (owner 2026-11-27); logo / background URLs kept, or rewritten with `--media-base-*`; **`order_prefix` copied as it is** (the payout system's key), and a creator without one gets the prefix V2 assigns at creation (migration 0049, `public.streamer_assign_order_prefixes()`, same transaction; the report counts them as `order_prefix_assigned`). The load fails if two prefixes are equal ignoring case or one starts the other (an order id would match both creators). These creators raise no `creator_created` alert: list them for the payout system from the report query in step 5 |
| `streamers_moderators`, `streamer_payment_health`, `payout_accounts`, `platform_voice_tiers`, `streamer_voice_tiers`, `soundboard_tnc_acceptances`, `terms_acceptances`, `partner_signups`, `tts_moderation_audit`, `rate_limits`, `system_alerts`, `visits`, `reviews`, `user_queries` | same names | copied column for column |
| `banned_donors` | same | copied; 0016's `unbanned_*` columns defaulted (NULL) |
| `user_signups` | same | copied; 0021's review columns defaulted, `review_status = 'legacy_unreviewed'` (what 0021 gave existing rows; the default is now `submitted`) |
| `donations` | 133 × `<slug>_donations` | copied (amounts, statuses, moderation, messages, audio timestamps, `is_hyperemote`, `legacy_source_table`); **`voice_message_url`, `hypersound_url`, `media_url`, `media_type`, `tts_audio_url`, `status_token_hash`, `upload_token_hash` loaded as NULL**; `payment_account`, `provider_payment_id` NULL (legacy recorded none). **Every unpaid legacy row (`pending` or `failed`) loads as terminal `failed` with `provider_order_id` NULL and no `order_lookup` row** (NV3-1): no late capture can complete a legacy order outside the creator / KYC rule and PAY-15; the reconciliation counts them and requires none open. The Razorpay webhook also refuses any imported order (`unknown_order`, nothing applied) |
| `donations.exchange_rate_inr` / `exchange_rate_id`, `exchange_rates` (0050) | — | not loaded: imported donations keep their legacy `amount_inr` with no snapshot (NULL). `exchange_rates` is V2-only; the load accepts rows the worker may already have fetched into it (`SEEDED_TABLES`) and never changes them |
| `donations.creditable_inr` / `credited_inr`, `donation_credit_events` (0031) | — | set by `public.donations_credit_backfill()` in the load transaction (see below) |
| `streamer_donator_totals` | same (`streamer_slug` → `streamer_id`) | copied **verbatim** |
| `order_lookup`, `moderation_actions` | same | copied (orphans: lookup dropped, moderation kept as audit); lookups of unpaid legacy orders are dropped (NV3-1) |
| `telegram_` / `discord_callback_mapping` | same | unexpired rows only; 0014's `recipient_id` / `moderator_id` defaulted (NULL) |
| `request_nonces` | same | unexpired rows only |
| `obs_tokens` | `obs_tokens` | **not migrated** (counted) |
| `platform_` / `streamer_soundboard_slots`, `soundboard_swap_log` | same | **not migrated** (counted): their files are not carried over |
| `api_keys`, `partner_api_keys` | same | **not migrated** (counted): old keys are reset, new ones issued in V2 (owner 2026-11-27) |
| `auth_sessions`, `password_reset_tokens`, `admin_emails`, `profiles`, `auth_migration_control` | same | not migrated (counted) |

Left empty (nothing to import; the guards are triggers keyed on the runtime roles or are paused for the loaded
tables, so they never block the migrator):

- PAY-15: `donation_reversals` (0032), `donation_accounting_evaluations`, `payment_accounting_events`, `payment_accounting_runs` (0034), the 0035 objects. `payment_accounting_state` keeps the migration's one row, `off`.
- Payment evidence: `payment_webhook_events`, `payment_integrity_events` (0029).
- Step-up (0025–0028, 0037): `webauthn_credentials`, `stepup_*`, `session_assurance`. `stepup_enforcement` keeps its `draft` row.
- KYC (0022–0023): `kyc_sessions`, `kyc_events`, `kyc_webhook_events`, `kyc_grace_grants`, `kyc_restrictions`, `kyc_enforcement_events`. `kyc_enforcement` keeps its `draft` row; `kyc_provider_config` may already be set.
- `creator_image_uploads` (0039): legacy logos and backgrounds get no image record ("validity is the row; legacy copies get no row"); step 6 copies them without one. The reconciliation requires the table empty.
- `creator_status_events`, `application_events` (0020–0021), `user_identities`, `user_invites`, `sessions`, `jobs`, `realtime_outbox`, `moderator_notifications`, `d1_hash_import_ledger` (written by step 4).
- Pricing (0036): its triggers check only `hyperchat_app` / `hyperchat_worker` writes (and are paused during the load), so legacy minimums and voice tiers outside today's bounds load unchanged and are never re-judged. With every trigger
  back on, the CI test shows the owner can still write such a value and `hyperchat_app` is refused (`check_violation`).

### PAY-15: how migrated donations and donor totals are loaded

Donations are copied with `credited_inr = 0` while the 0031 credit writer is paused, so no copied donation re-adds
itself to a total. Donor totals are copied verbatim. Then `donations_credit_backfill()` (0031: "also run by the cutover
ETL") allocates each bucket's total to its paid and approved donations, oldest first. Each credit is `min(amount_inr,
what is left)` and is recorded as one `backfill` audit row; the totals are not changed. A bucket whose total is below
its donations ("short") leaves its newest rows partly or not credited, so a later rejection can never debit below what
the total holds. The reconciliation reports how many buckets are short and by how much. Imported donations are never
reversed automatically (D17 PAY15-D8).

Evidence: `backend/tests/payments/test_legacy_cutover_etl_db.py` (CI, PostgreSQL 17; it also ran on PostgreSQL 15 until the PG15 job was retired on 2026-12-09, when DEV had moved to 17). It covers exact, short,
above-sum, no-total and total-only buckets, case variants of one name, and paid-but-rejected / pending / unpaid rows.
On that load the verifier reports exactly one finding, the I10 `baseline_unverified` that every database at head
reports until Phase 2B pins the I10 baseline (`I10_BASELINE_CONFIRMED = False`). It reports the same after the D1
import and after rejecting a partly credited migrated donation through the writer. The reconciliation accepts exactly
that finding, and nothing more once the baseline is confirmed.

## Runbook

Run Python only on script files, with `-B` (`python -B -m etl.…`), from a release that contains `backend/` and
`database/`.

**The production API stays stopped from step 3 until the step 3a gate passes.** Under `draft` KYC enforcement the
migrated creators take donations (deactivated owners' creators included), so nothing may serve production requests
(no sign-in test, no health-checked restart, no nginx reload that starts it) before enforcement is `active`
(security audit run-5, NV5-1). `api.hyperchat.space` resolves straight to the VPS (DNS-only on Cloudflare,
2026-11-28), so a started API is public at once.

**Before the window (checklist).**
- **F12-R re-evaluation** (security audit 2026-10-11, owner-accepted): imported bcrypt hashes make a wrong-password
  sign-in timing-distinguishable from an unknown email, revealing a migrated account not yet signed in since import.
  The decision said to re-evaluate before the production cutover with the D1 import. Record the owner's choice
  (keep, add a timing equalizer, or expire dormant bcrypt hashes) before step 4 runs.
- The open item under step 3 (drop and re-create vs the production KYC witness and backup sets) is decided.

1. **Freeze the legacy writes.**
   - Announce the window.
   - Stop donations, dashboard edits and signups on legacy.
   - Apply the D1 auth freeze (`docs/operations/d1-auth-freeze/`): password changes and resets frozen, ordinary
     sign-ins allowed.
   - Drain the in-flight writes and verify they have finished.
2. **Take the final snapshot.**
   - Dump legacy only after the drain.
   - Restore it read-only as `hyperchat_restore_test` on the restore cluster.
   - **[APPROVAL]** Narrow its ACL at once.
     - **Why:** a fresh restore re-creates the database with the default PUBLIC CONNECT and TEMPORARY, so every
       HyperChat runtime role reaches the legacy data again (security audit run-4).
     - **Run:** `deploy/postgres/narrow_database_acl.sh 5433 hyperchat_restore_test` (R0, read-only), then
       `--apply-r2`.
     - **Role `hyperchat`:** if R4 was applied, a restore leaves it NOLOGIN; the legacy dump's grants to it are
       still restored. The ETL source must then use `postgres` read-only
       (`docs/operations/backend-readiness-plan.md`).
     - **Isolation audit:** `check_isolation.sh dev` fails until R2 is applied again.
   - Any legacy write after this point invalidates the snapshot.
3. **ETL into production.**
   - **Hold media deletion first:** set `HYPERCHAT_MEDIA_CLEANUP_HOLD=true` in the environment's `api.env` before the cleanup timer can run, and keep it set until the data is loaded and any media copy is finished and checked: the cleanup deletes objects that no row names (`docs/uploads-api.md`).
   - Production must be a database migrated to head (0039 or later) with nothing else in it. The load refuses
     anything else and changes nothing.
   - Production today is an idle stack at 0009 whose API is running, so its tables may already hold rows (rate
     limits, visits, sessions, a bootstrap admin). First stop the production API, worker, alert delivery and timers (one
     cycle of alert delivery writes its state row, and the load then refuses). Then either:
     - migrate it to head and run the load: if the load refuses as "not fresh", the database is not empty; or
     - drop and re-create `hyperchat` (owner `hyperchat_owner`, the `setup_cluster.sh` grants), then migrate it to
       head.
   - **Open item, owner decision:** how a drop and re-create interacts with the production KYC restore witness and
     the backup sets (`/var/lib/hyperchat-kyc/prod.witness`, `/var/backups/hyperchat`). Decide this with the backup
     session before the window. This runbook does not guess.
   - Rehearse the same command first on a scratch database at head on the same snapshot.
   - Run:
     ```
     python -B -m etl.rehearsal --source "<restore_test, read-only>" --target "<hyperchat as hyperchat_migrator>" \
       --verify-dsn "<hyperchat as hyperchat_readonly>" --report cutover-report.txt --production-cutover
     ```
   - Add `--media-base-from <legacy r2 base> … --media-base-to <production media base>` if creator images sit on a
     legacy R2 host.
   - Stop unless it exits 0 (an overlapping legacy order prefix stops it: resolve it with the owner, then rerun).
     The report holds counts and sums only. Its "KYC live state" line shows `draft` here,
     with how many creators would take donations now: that is why step 3a comes next.
3a. **Switch KYC enforcement to `active`, with NO grace grants, before anything serves the production API** (owner
   decision 2026-11-27: "KYC required at launch"; moved here from after the sign-in test by security audit run-5,
   NV5-1). Needs the owner's approval reference for this window:
   ```
   python -B -m app.kyc.operator report
   python -B -m app.kyc.operator activate --confirm-database hyperchat --operator <name> --authorization <approval ref>
   ```
   (migration role, with `HYPERCHAT_KYC_WITNESS_PATH` set to the production witness; `docs/kyc-rollout.md`). Never run
   `grant`. Then the gate, which reads the live state:
   ```
   python -B -m etl.kyc_launch_gate --dsn "<hyperchat as hyperchat_readonly>" --confirm-database hyperchat
   ```
   **Do not start the production API until it prints PASS**: enforcement `active`, no grace grant, and no creator
   eligible under the live state. From here every migrated creator needs its owner's approved Didit KYC before new
   donations resume. Creators without an owner were loaded `pending` and stay out until an admin links an owner and
   KYC follows.
4. **Import the password hashes.** Follow `database/README.md` (D1): the read-only report, the dry run against the final
   Supabase state, owner review of every count, then `--apply` with the reviewed fingerprint. Administrator accounts
   are excluded (`target_admin_account`). Since migration 0118 the report, the dry run and `--apply` connect as
   `hyperchat_auth`, which could write an admin row, so the importer refuses one itself: an account promoted after the
   plan rolls the whole run back. Admins set their password by the admin path (owner decision below).
   - **Deactivate the Supabase-deleted and -banned accounts (NV3-3).** Those flags live only in Supabase `auth.users`
     (`deleted_at`, `banned_until`), not in the public dump, so the load keeps those V2 accounts active. The same
     importer, against the same frozen source, plans them in every dry run (`deactivate_banned_or_deleted`,
     `banned_or_deleted_already_inactive`; matched by the exact legacy id). Then, with the reviewed fingerprint:
     ```
     python -B -m etl.auth_hash_import --deactivate --expected-fingerprint <the reviewed source_fingerprint>
     ```
     It runs as `hyperchat_migrator` (owner role): 0024 refuses runtime roles every admin-row write, and 0027 makes
     a runtime-role `is_active` change need a step-up grant. It types-confirms, locks and re-verifies the source,
     writes in one transaction, only ever sets `is_active = false` and never re-activates. Re-run the dry run
     afterwards: `deactivate_banned_or_deleted` must be 0.
   - **Hold the accounts excluded pending identity resolution (NV4-3).** The approved D1 exclusion policy
     (2026-10-12) lets an excluded account recover by reset or Google sign-in only after its identity is resolved;
     otherwise it stays on hold. V2's only hold is `is_active = false`, because reset and Google sign-in check nothing
     else. So the same `--deactivate` run also turns off every active account in these categories, even when its own
     Supabase row is unflagged. Each dry run counts the active ones per category:

     | Category (importer exclusion) | Count (active, to hold) | What happens before DNS (step 7) |
     |---|---|---|
     | (a) legacy id with no Supabase row (`target_legacy_id_not_in_source`, e.g. a Supabase hard delete) | `hold_target_legacy_id_not_in_source` | deactivated; investigated per account, ownership unchanged (policy 2) |
     | (c) V2 email is the login of another Supabase id (`target_email_used_by_other_source_id`) | `hold_target_email_used_by_other_source_id` | deactivated pending manual review; never merged by email (policy 3) |
     | (d) email differs from its own Supabase row, case-only included (`id_match_email_mismatch`) | `hold_id_match_email_mismatch` | deactivated until reconciled against reliable identity evidence (policy 1) |

     Already-inactive accounts are only counted (`hold_already_inactive`). No other exclusion is held: an existing
     password, no source hash, an admin, or an account with no legacy id. A held owner's creator answers `no_owner`
     under the launch KYC rule, so it takes no donations.
   - **Releasing a hold** happens only after the account's identity is resolved, and only if the owner decides it, per
     account:
     - correct the email with D11 (`PUT /api/v1/admin/users/{id}/email`), or the ownership with D13;
     - then re-activate with `PATCH /api/v1/admin/users/{id}` and `{"is_active": true}` (admin, step-up
       `admin.user.change`);
     - recovery by password reset or Google sign-in is allowed only once that flow is configured and live-verified.
     The importer never re-activates.
   - **Grants:** none new. The Supabase read role already holds `SELECT (id, email, encrypted_password,
     email_confirmed_at, deleted_at, banned_until) ON auth.users` (D1, `database/README.md`), which covers both flags.
     The target role is the existing `hyperchat_migrator`.
   - **Email verification on first sign-in (migration 0051, owner "Verify on first sign-in").** The load leaves
     every imported account unverified (`users.email_verified_at` NULL) and every imported application confirmed (as
     of its legacy `created_at`); the ETL test pins both. What an imported user sees, in order:
     1. They sign in with their email and their legacy password. With the right password they get no session and a
        "Check your email" message (`403`, code `email_verification_sent`); a link valid for 1 hour is emailed. A wrong
        password gets the usual generic error and no email.
     2. They open the link (frontend `/verify-email`, `POST /api/v1/auth/email/verify`): "Your email is confirmed".
     3. They sign in again: it works, as it did before cutover. A Google sign-in with the same address at any point
        also verifies the account; so does completing a password reset.
     An expired or replaced link answers `email_not_verified`; signing in again (or `POST /api/v1/auth/email/resend`)
     sends a new one, at most 3 per account per hour. Administrators are excluded from D1 and from this rule: their
     sign-in is unchanged. See `docs/email-verification.md`.
5. **Reconcile and verify.**
   - Keep the step 3 report; it reconciles the load against the snapshot.
   - After step 4, re-run the importer's dry run: it must show 0 eligible and the applied rows as
     `target_already_has_password`. It must also show 0 `deactivate_banned_or_deleted` and 0 for each `hold_*`
     category. **The DNS switch (step 7) waits until every one of them is 0.**
   - Run `python -B -m app.payments.operator verify` as `hyperchat_readonly`. It must report clean, or only I10
     `baseline_unverified` before Phase 2B.
   - Re-run `python -B -m etl.kyc_launch_gate` (step 3a): it must still PASS.
   - Hand the payout system every creator's order prefix (migrated creators raise no `creator_created` alert), as
     `hyperchat_readonly`: `SELECT streamer_slug, streamer_name, order_prefix FROM public.streamers ORDER BY 1`.
     Every row has one (migration 0049); the report's `order_prefix_assigned` says how many the ETL assigned.
   - Only now start the production API, and sign in with a migrated account.
6. **Copy the profile and background images** (`legacy-asset-migration-plan.md` section 8, option A).
   - Until this step, `brand_logo_url` / `background_url` still hold their legacy values, e.g. `/assets/streamers/…`
     paths.
   - Copy the objects to the production bucket, apply the reviewed per-creator mapping, and check that no
     `legacy_frontend_path` cell remains for a migrated creator.
7. **Switch DNS and the frontend** only after steps 3–6 (and 3a) pass. Keep legacy read-only for rollback; any write to V2 after
   the switch makes a rollback a separately approved plan.
8. **Streamers create new OBS tokens** in the V2 dashboard and re-add their browser sources (alert, leaderboard, goal).
   No legacy overlay URL works.
9. **Retire the ETL source (after the rollback window, separately approved):**
   - Drop `hyperchat_restore_test` on `15/restoretest`.
   - In the same step, drop the Supabase roles `anon`, `authenticated` and `service_role` (security audit S9, 2026-11-27).
   - They exist only for this restore: they hold nothing in `hyperchat_dev` or `postgres`, and every grant, default privilege and RLS policy naming them is in `hyperchat_restore_test`. They are NOLOGIN, have no members and own nothing.
   - Never drop them while the source may still be restored: the legacy dump's `pg_restore` re-grants to them.

### After the cutover: money captured on legacy orders

**Facts (owner, 2026-11-27):**
- The 5-minute payment limit is a Razorpay dashboard setting.
- Capture is automatic, and late-approved payments (slow UPI or bank approval) are captured anyway.
- V2 uses the same Razorpay account and keys as legacy.

So a donor who started a legacy payment before the freeze can be charged after the cutover. V2 never applies such a
payment: its legacy order loads `failed` with no order id (NV3-1), and the webhook refuses imported orders. Instead
the webhook records it and raises a `captured_without_donation` operator alert (`docs/alerting.md`) with the payment
id, order id, amount and account, once per payment.

1. **Watch the alerts for 5 days after the freeze.**
   - Razorpay's late-authorization window for this account is **not verified** here, so 5 days is the conservative
     pick.
   - Read the Discord channel and `GET /api/v1/admin/payments/captured-without-donation`.
   - `GET /api/v1/admin/payments/integrity`, and the `payment-integrity-report` CLI's exit 1, report every unresolved
     one.
2. **Refund each one by hand** in the Razorpay dashboard: Payments → the payment id → Refund, full amount.
   - **Check the payment at the provider before you refund it.** For a Stripe payment, ask first whether the partner has
     already been asked.
   - V2 never refunds automatically.
   - Then record it with `POST /api/v1/admin/payments/captured-without-donation/{payment_id}/resolve` and
     `{"reason": "refunded", "refund_id": "rfnd_…"}`. The administrator needs a passkey for this (0134).
   - Use `not_charged` (the payment failed or was voided) or `duplicate` only when the dashboard shows that.
   - The resolution is an append-only, audited row with the admin's id.
3. **Sweep once, at the end of the window.** A webhook can be missed (for example while the Razorpay webhook URL still
   pointed at legacy).
   - In the Razorpay dashboard, list every payment captured since the freeze.
   - Any payment whose order is not a V2 order is money with no V2 donation. A V2 order is
     `SELECT provider_order_id FROM public.donations WHERE legacy_source_table IS NULL`.
   - Refund each one as in point 2. If it has an open alert, resolve that too.
4. **Keep the Razorpay webhook pointed only at V2** from the switch on. A legacy endpoint that still receives
   `payment.captured` could complete a legacy donation in the old system that nobody sees.
5. **An old legacy order id cannot be reused in V2.**
   - Checkout creates its own Razorpay order and takes no order id.
   - Confirm is keyed by the V2 order and its status token, and checks the Checkout signature against that donation's
     own order.
   - Test: `test_a_legacy_order_id_can_never_be_presented_in_a_v2_confirm`.

**Abort:** before step 7, drop the production database, re-create it at head and repeat from step 2. After a step 4
`--apply`, follow the D1 abort rules (never re-run the importer blindly).

## Owner decisions (2026-11-27)

1. **KYC of migrated creators: "KYC required at launch".** The ETL keeps every creator on `kyc_track = 'legacy'`
   with its owner as baseline. At cutover KYC enforcement is switched to `active` with no grace grants (step 3a, before the API serves anything), so
   under `public.kyc_donation_decision` every migrated creator answers `kyc_required` until its owner's Didit KYC is
   approved. The reconciliation reports the count and fails if any creator would be eligible or a grace grant exists.
   Phase B (0040 PAN evidence, 0041 automatic activation, the payout hold) may change these rules; revisit then.
2. **Active creators without an owner: "set to pending".** The ETL loads them `pending` (other statuses unchanged), so
   they take no donations until an admin links an owner and KYC follows. This also closes the draft rule's NULL =
   NULL baseline match. The reconciliation reports the count and fails if any active creator has no owner.
3. **Old links and keys: "reset all".** Donor `status_token_hash` / `upload_token_hash` are cleared; `api_keys` and
   `partner_api_keys` are not carried over (partners get re-issued keys).
4. **Admins set a new password:** they stay excluded from the D1 import (`target_admin_account`).
5. **Soundboards start empty**, platform defaults included (accepted under the fresh start).
6. **Open, for the production session:** how a drop and re-create of `hyperchat` interacts with the production KYC
   restore witness and the backup sets (step 3).

## Future migrations (onboarding Phase B, 0038–0042)

The ETL targets 0039. 0038 adds a function and a changed trigger function; 0039 adds `creator_image_uploads`, which the load leaves empty (checked by the reconciliation). Neither adds a column to a loaded table. When a Phase B migration merges, the ETL and its CI test must follow:

- **0038** (invite guard exception, merged 03e7c02): no ETL change (checked). Legacy users get no invite rows.
- **0039** (creator image records, merged aeb3ce8): `creator_image_uploads` stays empty for migrated creators; legacy images are copied without a record (step 6).
- **0040** (multiple Didit accounts / PAN evidence): migrated owners have no KYC sessions, so nothing to import.
  Confirm that the new columns default safely for legacy creators.
- **0041** (automatic activation) and the payout hold: decide what a `legacy` creator gets. Revisit owner decision 1.
- **0042**: same rule.
- **pg_temp hardening** (security audit 2026-11-26; its revision number is set at merge, after or before Phase B):
  `ALTER FUNCTION ... SET search_path` on 11 SECURITY DEFINER payment functions. No table, column or row changes:
  no ETL change. The reconciliation's I10 expectation (`baseline_unverified` only) is unchanged.
- Any column added to a straight-copied table must be listed in `etl.mapping.V2_ONLY_COLUMNS` (and `LEGACY_VALUES` if
  existing rows got a value). `test_etl_mapping` fails otherwise.
- Any new table that holds rows at head must be added to `rehearsal.SEEDED_TABLES`, or the fresh-target check
  refuses the load.
