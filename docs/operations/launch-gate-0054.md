# Migration 0054: the production checkout launch gate (SEC-03, SEC-06)

Design of record: the payment-authenticity register (`0052-FINAL-REGISTER.md`: SEC-03, SEC-06, tests 41-45) and P0
§4.3. 0054 must be fully applied, and the SEC-06 monitor running, before production checkout opens.

> **Hard deploy rule (coordinator 2026-11-30).** Applying 0054 stops the worker from sending operator alerts. DEV and
> production must never run 0054 without `hyperchat[-prod]-alert-delivery` running: the release that migrates to
> 0054 installs and starts that unit in the same window. `deploy/tools/check-alert-delivery.sh pre <env> <commit>`
> must pass before the migration and `... post <env>` after the unit starts; a FAIL stops the release
> (deploy/README.md step 4).
> Readiness also reports `alerts_undelivered` while any critical alert has gone undelivered for more than 15 minutes.

## What 0054 changes

| Object | Runtime roles (`hyperchat_app`, `hyperchat_worker`) after 0054 | Written by |
|---|---|---|
| `realtime_outbox` | SELECT; UPDATE of `status, attempts, available_at, locked_by, locked_until, published_at, last_error` only; no INSERT / DELETE / sequence | `realtime_emit` (allow-listed events; donation events only for that creator's paid donation; `new-donation` / `vaani-celebration` once; `audio-now-playing` only with its OBS claim; none about a fully reversed donation, 0149), `realtime_outbox_purge` (maintenance) |
| `jobs` | SELECT; UPDATE of `status, attempts, available_at, locked_by, locked_until, started_at, completed_at, last_error, result` only (never `claim_no`, 0116); no INSERT / DELETE | `job_enqueue` (paid; `donation_audio` approved with no generated audio; `moderator_notify` once; transcriptions only through `transcription_request`, 0116), `jobs_purge` (maintenance) |
| `system_alerts` | SELECT only | `system_alert_record` (runtime), `system_alert_claim` / `system_alert_delivered` (`hyperchat_alertdelivery` only), `payment_monitor_alert` / `payment_monitor_heartbeat` (`hyperchat_paymonitor` only) |
| `moderation_actions` | SELECT, INSERT (no UPDATE / DELETE: the replay rate counts it) | the dashboard, the bots, `donation_audio_replay` |
| `donations` audio columns | `audio_played_at` only NULL -> now() (the OBS claim); `tts_audio_url` only NULL -> a URL, or -> the silence object; `created_at` frozen (`donations_audio_guard`) | the replay goes through `donation_audio_replay` (30 per creator and hour; since 0149 also once per donation in 10 seconds, and never a fully reversed donation) |
| `payment_monitor_runs` | nothing (readonly SELECT) | `payment_monitor_heartbeat` |

The state guards (`realtime_outbox_state_guard`, `jobs_state_guard`) allow exactly the transitions the publisher and
the worker make; a published, failed, expired, skipped, succeeded or failed row never moves again. They bind every
role but the owner (`current_user`), so the owner-run recovery of 0053 is not bound.

## The readiness gate

`SELECT public.payment_launch_readiness()` (app, readonly) answers `{"ready": bool, "problems": [...]}`:
- `definer:<function>`: a 0054 writer missing, not SECURITY DEFINER, or not the owner's;
- `trigger:<rel.trigger>`: a guard missing or disabled;
- `write:<role>[:<table>]`: a write right restored to a runtime, monitor or delivery role;
- `monitor_missing` / `monitor_failing` / `monitor_stale`: no monitor run, the last one failed, or none in 15 minutes;
- `alerts_undelivered`: a critical alert undelivered for more than 15 minutes, whatever its delivery state (0107,
  `docs/alerting.md`). Only one the owner acknowledged no longer counts, and the answer's `alerts_acknowledged` says
  how many there are. An alert 0054 had given up, or one that expired, is re-armed with
  `SELECT public.system_alert_rearm(<alert id>, '<operator>', '<reason, 10-200 characters>')` as the owner (through
  the migrator; owner only). Its delivery count goes back to 0 and it is sent again; nothing else of it changes. This
  writes an `alert_rearmed` audit alert (who, which, why), which is delivered too, and allows at most 10 re-arms an
  hour.

`app.launch_gate.checkout_readiness` treats a missing function (0054 not applied), an error or a malformed answer
as not ready. Production's gate is `app.launch_gate.launch_readiness`: `checkout_readiness` plus (migration 0092, L-C,
`docs/legal-acceptance.md`) three problems of its own:
- `viewer_terms_not_published`: no Viewer Interaction Terms version is in effect. The operator publishes one
  (`python -m app.legal.operator publish --document viewer_terms ...`, or waits for a published version's effective
  time);
- `viewer_terms_not_required`: the switch is off. The operator, as the owner, runs `SELECT
  public.legal_set_viewer_terms_required(true, '<operator>', '<owner approval reference>')` (refused while nothing is
  in effect; only after the donor page sends the confirmation);
- `viewer_terms_unavailable`: the registry or the switch could not be read (0092 not applied, a lost connection).
  Apply 0092, or restore the connection.
Production checkout refuses while it is not ready; moderation, OBS and the dashboard never consult it.
The migration itself refuses to finish unless every non-monitor check passes.

## The two new roles and processes

**Prerequisite of the migration:** `deploy/postgres/roles.sql` must run on the cluster before `alembic upgrade` to
0054 (its grants name both roles), with the pg_hba line and the database CONNECT for them. **Later, separate owner
go:** the OS users, pg_ident lines, env files and units of the two processes. Between the two, alerts are recorded
but nothing is sent to Discord (the worker no longer delivers), and the SEC-06 monitor does not run, so production
checkout readiness reports `monitor_missing`.

| Role | OS user (DEV / production) | Process | Rights |
|---|---|---|---|
| `hyperchat_alertdelivery` | `hyperchat-alerts` / `hyperchat-prod-alerts` | `python -m app.alert_delivery` (`hyperchat[-prod]-alert-delivery.service`) | EXECUTE `system_alert_claim`, `system_alert_delivered` |
| `hyperchat_paymonitor` | `hyperchat-paymonitor` / `hyperchat-prod-paymonitor` | `python -m app.paymonitor` every 5 min (`hyperchat[-prod]-paymonitor.timer`) | SELECT `donations (id, provider_order_id, provider_payment_id, payment_status, payment_account, legacy_source_table, created_at)`; EXECUTE `payment_monitor_alert`, `payment_monitor_heartbeat` |

Both are LOGIN NOINHERIT with no memberships, peer-mapped from their own OS user only (`pg_ident.conf`,
`pg_ident.production.conf`; `deploy/check_isolation.sh` checks it), and each process refuses to run with any other
database role. Environment files: `deploy/alert-delivery.env.example`, `deploy/paymonitor.env.example`. Installing the
processes means: create the OS users (no supplementary groups), create their release trees
(`install -d -o root -g <user> -m 750 /opt/<user> /opt/<user>/releases`), copy and switch the release into them with
`deploy/tools/release-trees.sh` (RG-1, deploy/README.md "Process release trees"), add the pg_ident lines, write the
env files (`root:<user> 0640`), enable the units, and check that `deploy/check_isolation.sh <env>` prints only `OK`
for them. Each process runs its own root-owned copy of the API's release, never the API's tree or group (which would
also open `api.env` and the step-up socket). None of that is done by the migration, and none of it is authorized by
this change.

## The SEC-06 monitor

Each run asks Razorpay (read-only, the account's own key) for payments created (Razorpay's `created_at`, not the
capture time: a payment captured late is alerted at once) between 3 days and 15 minutes ago,
page by page (at most 20 pages of 100; more fails the run, never silently cut), keeps the captured ones, and compares
them with the donations by order id. Pending V2 orders past 15 minutes that the list did not show captured are looked
up one by one (at most 50 per run). A captured payment whose order has no donation, or whose donation is not paid,
gets one critical `payment_capture_unfinalized` alert (order id, payment id, account; never again for that payment).
Provisional, like the 15-minute threshold (OD-7): the 3-day window and the 2000-payment page cap (every status,
rescanned each run). A failed run closes production checkout until the next good one, so check the account's real
volume against the cap before P7. The monitor never completes a donation: recovery is the audited single-operator
recovery (SEC-04). Contacting
Razorpay needs the provider-contact authorization (P3 on DEV, P7 in production).

## Rollback

`alembic downgrade 0053` restores 0007's grants on the three tables and `moderation_actions` and drops what 0054
added (the monitor's run history goes with it). The roles stay in the cluster (roles.sql), holding nothing.
Code: `deploy/tools/release-trees.sh switch <env> <previous>` moves the API's, alert delivery's and the monitor's
`current` back together (`copy <env> <previous>` first if the process trees never held it); below 0054 stop and
disable alert delivery and the monitor timer instead of running them.
