# DEV smoke suite: the permanent fixture creator and what a run may write

Owner decision 2026-12-14. Applies to `tests/e2e/smoke_dev_backend.py`, `tests/e2e/smoke_policy.py` and
`tests/e2e/smoke_fixture.py`.

## Why

Until this change each run created a throwaway creator, inserted two credited donations on it ("Smoke Supporter" 500
INR, approved through the dashboard, and "Smoke Hidden" 30 INR, auto-approved), and at the end **disabled
`donations_credit_delete_guard`** to delete them. The credit writer's audit (`donation_credit_events`, append-only, no
foreign key) kept 2 rows per run for a creator that no longer existed. On 2026-12-12 that was 16 rows, 4,240 INR, which the
verifier reports as `Erratum-1 excluded_bucket_net_credit`.

Those rows stay as they are: historical records are never modified or deleted. This change only stops new ones. Every run of
the old suite after 2026-12-12 adds 2 more, so count them again (last query below) before relying on the number.

## The rules

1. **A run never credits money.** Its own donations are paid but stay `pending`, `rejected` or banned
   (`credited_inr = 0`). `make_donation` refuses any other moderation status.
2. **Credited money lives on one permanent fixture creator.** The suite reads it, hides and unhides its 30 INR message
   through the dashboard API as the run's administrator, and never approves, rejects or deletes it.
3. **Cleanup never touches a database guard.** Nothing under `tests/e2e` may contain `DISABLE TRIGGER`,
   `session_replication_role` or similar; the CI test `test_no_smoke_script_ever_disables_a_trigger_or_a_guard` greps
   for it.
4. **A credited donation or credit history of a run's creator fails the cleanup loudly.** `ambiguities()` refuses the
   whole cleanup (nothing deleted) when any `donation_credit_events` row names a run creator; `delete_donations()`
   refuses a credited donation. The run journal turns dirty and the next run refuses to start. Find out what credited
   it; do not delete anything by hand.
5. **Per-run creators are only for flows with no credited money** (moderation of pending donations, bans, D13 owner
   transfer, D9 upload cleanup, lifecycle, admin and onboarding).

## The fixture

| | |
|---|---|
| Slug | `smokefixture-dev` (never a run-tag form, so no cleanup can select it) |
| Creator | status `pending`, no owner (`user_id` NULL), goal active since before its donations |
| Donations | `smokefixture-dev-500` Smoke Supporter 500 INR `approved`; `smokefixture-dev-30` Smoke Hidden 30 INR `auto_approved`, message "hide me", visible |
| How written | inserted once as `hyperchat_owner` through the normal 0031 credit writer (no guard touched); the approval's `donation_audio` job is enqueued as a dashboard approval does |
| Credit history | exactly 2 writer rows, net 530, matching `streamer_donator_totals` and goal progress |

### Isolation and how each path is closed

Enforced by the database for every runtime role; the self-check (`smoke_fixture.problems`) refuses any drift, before every
run and after it.

| Path | Closed by |
|---|---|
| Activation (needed by every payout path and every public page) | `pending` to `active` is refused for an ownerless creator, for every role: 0091 `streamers_legal_activation`, SQLSTATE HCL01. The API roles change a status only through `kyc_change_creator_status`, which suspends only an active creator (0023). Direct SQL as the schema owner can still write `suspended`; the self-check refuses that. Test: `test_no_role_activates_the_pending_ownerless_fixture` |
| Ledger posting / payout candidates (M-LB1, 0067, 0083, 0090 walk) | No provider ids, so the Razorpay and Stripe posters answer `out_of_scope` and the pending scan skips it; candidates come only from ledger rows. Test: `test_the_fixture_donations_are_never_posted_to_the_ledger` |
| Payout shadow build (0075) | `creator_not_active` (status `pending`) |
| Payout batch close, approval, manifest, export (0090, 0097) | No owner, so no `payout_accounts` row: `account_missing`; and the batch re-check refuses a non-active creator. Test: `test_the_fixture_has_no_payout_account_and_no_owner_to_hold_one` |
| KYC (0022, 0023, 0041) | No owner, so no KYC session, approval or payout hold can name it; it never takes new donations (not active) |
| Agency / partner funds (0062-0081) | An affiliation reaches a creator only through its application (`user_signups.streamer_id`); the self-check refuses one |
| Settlement records and sync (0094, 0099) | No table names a creator. A settlement line is matched to a donation by its provider payment id, and the fixture has none; the self-check reads the matches by donation |
| FX records (0083, 0098) | Written only for a donation in the ledger; the self-check reads them by creator |
| Owner-recorded ledger adjustments (0075, owner-only) | The self-check refuses any ledger, payout, KYC, agency, invoice, settlement or partner row naming the fixture |
| Public listing and pages | `app.public.repository.VISIBLE` is `status = 'active'`. Test: `test_the_fixture_is_never_listed_or_served_publicly`; the suite also checks the page is 404 and the list omits it |
| Production cutover ETL (`docs/operations/legacy-cutover.md`) | `database/etl/rehearsal.py` reads only the read-only legacy restore `hyperchat_restore_test` (legacy tables `auth_users`, `<slug>_donations`); a V2 database is refused as a source. Test: `database/tests/test_etl_mapping.py::test_the_cutover_never_reads_a_v2_database` |

Residual, outside these guards (by design): the database owner role can change anything; a DEV backup restored by hand
into production would carry every DEV row (no tool does this; `backup-recovery.md` restores per environment). An
administrator could assign the fixture an owner through the owner-transfer route; the next run then refuses and the
self-check names it.

Aggregate counters only: `/api/v1/metrics/platform` counts every paid donation, the fixture's two included.

## One-time creation (needs a separate owner go: it writes to DEV)

On the DEV host, as root, from a checkout at the deployed commit, with the release's Python:

```bash
cd "$SMOKE"   # the checkout
PYTHONDONTWRITEBYTECODE=1 /opt/hyperchat/current/venv/bin/python -B tests/e2e/smoke_fixture.py           # dry run
PYTHONDONTWRITEBYTECODE=1 /opt/hyperchat/current/venv/bin/python -B tests/e2e/smoke_fixture.py --apply   # the write
PYTHONDONTWRITEBYTECODE=1 /opt/hyperchat/current/venv/bin/python -B tests/e2e/smoke_fixture.py --check   # read-only
```

- The dry run creates everything in one transaction, runs the self-check inside it, prints `ROLLED BACK (dry run)`
  and `self-check: ok`, and commits nothing.
- `--apply` commits only when the self-check inside the transaction is clean (`COMMITTED`). Run again, it prints
  `already present` and changes nothing. A partial or foreign fixture is refused, never repaired.
- It refuses any database but `hyperchat_dev` (`HYPERCHAT_SMOKE_DB`, default `hyperchat_dev:5433`).
- The DEV worker then renders the approval's (silent) audio; the suite's worker check reads it.

### Verification queries (read-only, as `postgres` on DEV)

```sql
SELECT id, status, user_id, goal_is_active, goal_activated_at FROM public.streamers
 WHERE streamer_slug = 'smokefixture-dev';                                   -- pending, NULL owner, goal on
SELECT order_id, donor_name, amount_inr, payment_status, moderation_status, message_visible, credited_inr,
       provider_order_id, provider_payment_id, legacy_source_table
  FROM public.donations WHERE order_id LIKE 'smokefixture-dev-%' ORDER BY 1; -- the 2 rows, credited 30 / 500, no ids
SELECT cause, delta_inr, actor FROM public.donation_credit_events e
  JOIN public.streamers s ON s.id = e.streamer_id AND s.streamer_slug = 'smokefixture-dev';  -- 2 writer rows, 530
SELECT j.status, j.result->>'outcome' FROM public.jobs j JOIN public.donations d ON j.dedupe_key = d.id::text
 WHERE d.order_id = 'smokefixture-dev-500' AND j.kind = 'donation_audio';    -- succeeded / silent
SELECT count(*) FROM public.ledger_entries e JOIN public.streamers s ON s.id = e.streamer_id
 WHERE s.streamer_slug = 'smokefixture-dev';                                 -- 0
SELECT count(*) FROM public.donation_credit_events e
 WHERE NOT EXISTS (SELECT 1 FROM public.streamers s WHERE s.id = e.streamer_id);  -- 16 on 2026-12-12; unchanged by a run
```

## If a run stops between hide and unhide

The next run refuses: "the smoke fixture is not in its starting state ... message hidden". Unhide it through the
dashboard API as an administrator (`POST /api/v1/dashboard/streamers/smokefixture-dev/donations/<id>/moderation`
`{"action": "unhide_message"}`). Never edit the row directly.

## Coverage this moves

A fresh approval credits money, so a run no longer exercises on DEV:

- pending to approved through the dashboard;
- the worker processing a **new** approval (it checks the fixture's one-time approval instead);
- OBS audio claim, replay and Media Source playback of an approved alert (creator A has nothing approved; a fixture
  OBS token would outlive the run).

The backend CI suites still cover these against a scratch database (`backend/tests/dashboard`, `backend/tests/jobs`,
`backend/tests/obs`). Each run adds a few non-money rows to the fixture: two `moderation_actions` rows (actor cleared
when the run's administrator is deleted) and their realtime outbox events.
