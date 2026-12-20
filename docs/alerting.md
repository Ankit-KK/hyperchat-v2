# Operator failure alerts

Failures that need an operator are recorded in `public.system_alerts` (migration 0005; its columns are used as they
are). They can be sent as one Discord message each to an operator channel (owner decision 2026-11-25). Code:
`backend/app/alerts.py`. The worker (`python -m app.worker`) records them (the payment-hold scan runs there);
delivery is its own process, `python -m app.alert_delivery`, under its own OS user and database role (migration
0054, below).

**Migration 0054 (SEC-03): with the API / worker credential, alerts cannot be deleted, rewritten, marked delivered,
given up or replayed; recording is checked and rate-bounded.** (Residual: that credential can still record
well-formed alerts within each kind's hourly rate, and spending the rate drops that kind's later alerts for the hour,
which raises one `alerts_rate_limited`.)
- No runtime role may INSERT, UPDATE or DELETE `system_alerts`. Rows are written by `system_alert_record(kind,
  source, code, context)` (SECURITY DEFINER): the kind's fixed source and severity, a reason code, a flat context of
  short ids (never `kind` or a `delivery_*` key); a resolution only of an open capture. At most 60 rows per kind and
  hour (resolutions: 200); beyond that one `alerts_rate_limited` row per kind and hour, and the alert is not written.
- The payment-critical kinds are not on that path at all: only the definer that observes the fact writes them, so
  the API / worker credential can neither forge them nor spend their budget. `captured_without_donation`: 0053's
  receive definer; `payment_recovered` / `payment_recovery_refused`: 0053's recovery definer;
  `payment_capture_unfinalized` / `payment_monitor_failed`: the SEC-06 monitor's definers; `alert_rearmed`:
  `system_alert_rearm` (owner only).
- Only `hyperchat_alertdelivery` (deploy/postgres/roles.sql, mapped from its own OS user only) can claim an alert
  (`system_alert_claim`) and record the outcome (`system_alert_delivered`). `notified_at` is set once and never
  cleared, and the attempt count only grows.

## What is alerted

| Kind | Source | Written when | Code (`message`) | Ids (`context`) |
|---|---|---|---|---|
| `job_failed` | `worker` | a background job finishes `failed`: its attempts ran out, or it hit a permanent error | the job's reason code (`provider_auth`, `max_attempts`, ...) | `job_id`, `job_kind`, `dedupe_key` (the job's subject id) |
| `invite_failed` | `auto_invite` | an automatic creator invitation stopped: its fifth email failed, or the database refused it (step-up `active`; `docs/onboarding.md`) | the email failure code (`transient`, ...) or `stepup_refused` / `guard_refused` | `signup_id`, and `invite_id` after a failed email |
| `kyc_account_unavailable` | `kyc` | a creator owner's KYC start was refused because their Didit account cannot take a session (migration 0040, docs/kyc.md "Didit accounts") | `account_disabled`, `account_revoked`, `account_at_cap`, `no_account_available`, `account_key_missing`, `primary_workflow_mismatch` | `account`, `user_id` |
| `captured_without_donation` | `payments` | a signed `payment.captured` or `payment.authorized` webhook names an order V2 has no donation for: an unknown order, or an imported legacy order (never applied, NV3-1). Razorpay auto-captures, late-approved payments included, and V2 shares legacy's account, so a legacy order created before the cutover freeze can be paid afterwards. **The donor was charged and must be refunded by hand.** Written by the receive definer itself (migration 0053), as the owner, in the receive transaction (it commits or rolls back with the webhook's event row); also a signed `payment.captured` that failed on a mismatch. One alert per payment id (an advisory lock per payment id serialises the check and the insert; `payment.authorized` then `payment.captured`, and redeliveries, add nothing). Severity `critical` | `refund_required` | `payment_id`, `order_id`, `account`, `event_type`, `amount_paise`, `currency`, `donation_id` (only for an imported order) |
| `captured_without_donation_resolved` | `payments` | an admin marked one resolved: `POST /api/v1/admin/payments/captured-without-donation/{payment_id}/resolve` (admin + CSRF). Append-only audit row; also delivered | the reason: `refunded` (needs the refund id), `not_charged` or `duplicate` | `payment_id`, `reason`, `actor_user_id`, `refund_id` |
| `exchange_rates_refused` | `exchange_rates` | migration 0065 (F-1), written by the database only: `exchange_rates_record` refused a fetched version (a future, historical or older publication date, other rates for the newest date, an empty table, or a move of 10 % or more against the newest version or 15 % or more against the 7-day reference; docs/payments-api.md "Exchange rates"). The last good rates stay in use. Once a day per reason | the reason, e.g. `future_date`, `no_reference`, `moved_usd`, `anchor_moved_eur` | `rate_date`, `newest_id`, `reference_id` |
| `exchange_rates_recorded_move` | `exchange_rates` | a recorded version moved 5 % or more in some currency against the 7-day reference (0065); the rates are used, the owner checks the source. Each such version | `recorded_move` | `rate_id`, `reference_id` and the move per currency |
| `exchange_rates_fetch_failing` | `exchange_rates` | three failed fetches were reported since the last confirmed one (within a day) (0065). Once a day | the last failure, e.g. `http_503`, `unavailable` | `failures` |
| `exchange_rates_not_current` | `exchange_rates` | the newest version was last confirmed more than 3 days ago, or none exists; checked by the rates unit on each failure and by the worker hourly (0065). Donations go on at those rates until 0056's freshness rule refuses them. Once a day | `not_confirmed` or `no_rates` | `rate_id`, `rate_date`, `confirmed_at` |
| `exchange_rates_owner_override` | `exchange_rates` | the owner inserted a version with source `owner_override` (0065's audit trigger). Each override; severity `warning` | `owner_override` | `rate_id`, `rate_date`, `previous_id`, `by`, `operator` and the move |
| `ledger_payout_blocked` | `ledger` | a shadow payout evaluation for a creator was blocked (0075, OD-7): PAY-15 accounting not active, creator not active, an open KYC payout hold, an unmirrored reversal, a fee above 11 %, or an evaluation error. The blocked row in `ledger_payout_instructions` keeps the evidence; no instruction is built until an evaluation succeeds. Also raised with the reason `pay15_hold` when a donation with a PAY-15 hold or an open dispute is withheld (OD-4 (a)): the rest of the creator's balance is still evaluated and the instruction records `held_inr_paise`. Once per creator and reason per day; severity `critical` | the reason, e.g. `ledger_behind` or `pay15_hold` | `streamer_id`, `instruction_id`, `detail` (SQLSTATE of an error), `held_inr_paise` |
| `creator_created` | `admin` | a creator was created: `POST /api/v1/admin/creators`, or an application approval (owner 2026-11-29, "Yes, alert me"), so the owner registers it in the payout system, which attributes payments by the order prefix. Best effort: a failed write is logged and the creator stands | `admin_create` or `application_approve` | `streamer_id`, `slug`, `name` (the public display name) and `order_prefix`. No personal data |
| `authority_changed` | `admin` | an admin changed a user's role, active state or linked creator (`PATCH /api/v1/admin/users/{id}`), or recovered a user's email (D11, `PUT /api/v1/admin/users/{id}/email`). The Discord copy is the off-server record `docs/backup-recovery.md` re-applies from after a whole-database restore. Best effort: a failed write is logged and the change stands | `user_updated` or `email_recovered` | `target_user_id`; for `user_updated` also `changed` and the new value of each changed field (`role`, `is_active`, `streamer_id`). Never an address |
| `payment_on_hold` | `payments` | a creator's `streamer_payment_health` row goes on hold, or its hold reason changes; a hold that clears and comes back is alerted again | `invalid_key` or `missing_key` | `streamer_id` |
| `payment_capture_unfinalized` | `payments_monitor` | SEC-06 (migration 0054, `app.paymonitor`): Razorpay lists a payment captured more than 15 minutes ago whose order has no donation here, or whose donation is not paid. Independent of the webhook. **The operator checks the webhook delivery log, resends the webhook, and only then recovers through the audited single-operator recovery (SEC-04).** Severity `critical`. Once per payment id, never again (and none once the donation is paid) | `capture_unfinalized` | `order_id`, `payment_id`, `account`. No donor data |
| `payment_monitor_failed` | `payments_monitor` | a monitor run failed (a Razorpay error, its page cap, a database error). Checkout readiness refuses production checkout meanwhile. Once per hour and reason | `razorpay_<reason>` or `monitor_error` | `run_id` |
| `payment_dispute_opened` | `payments_reversals` | migration 0084 (W4 B), written by `payment_reversal_monitor` (each `app.paymonitor` run, both providers): signed evidence of a dispute. Once per dispute. Severity `critical`, `error` for an inquiry (phase `retrieval`) | `dispute_opened` | `key` (the dispute reference), `provider`, `provider_ref`, `payment_id`, `donation_id`, `streamer_id`, `phase`, `status`, `amount_paise`, `currency` |
| `payment_dispute_closed` | `payments_reversals` | a dispute's current status is `won`, `lost` or `closed` (0084). Once per dispute and status. `critical` when lost, else `error` | `dispute_won`, `dispute_lost` or `dispute_closed` | as `payment_dispute_opened` |
| `payment_dispute_funds_withdrawn` | `payments_reversals` | the provider withdrew the disputed funds (a Stripe balance withdrawal, or a deducted amount) (0084). Once per dispute; `critical` | `funds_withdrawn` | as `payment_dispute_opened` |
| `payment_refund_succeeded` | `payments_reversals` | signed evidence of a processed refund (0084, OD-3 (a)). Once per refund. `error` for a full refund, one at or above `HYPERCHAT_PAYMENT_REFUND_ALERT_INR_PAISE` (default 500000, INR 5,000, pro rata of the donation's INR amount) or one not of a donation's completing payment; `info` otherwise | `refund_succeeded` | as `payment_dispute_opened` |
| `payment_refund_failed` | `payments_reversals` | a refund that was processed is now failed (0084). Once per refund; `error` | `refund_failed` | as `payment_dispute_opened` |
| `payment_reversal_held` | `payments_reversals` | PAY-15 holds a donation's reversal (any hold code) (0084). Once per donation, hold and evidence; `error` | the hold code, e.g. `H-DISPUTE-MODE` | `key`, `donation_id`, `streamer_id`, `provider`, `hold` |
| `payment_reversal_failed` | `payments_reversals` | OD-7 (0084): the API's in-transaction evaluation of new evidence failed and was rolled back to its savepoint; the evidence and the completion are kept and the donation stays blocked from payout (`evaluation_pending`). `python -m app.cli payment-accounting-sweep` evaluates it again. Once per donation and evidence; `critical` | `evaluation_failed` | `key`, `donation_id`, `streamer_id`, `provider`, `sqlstate` |
| `payment_accounting_backlog` | `payments_reversals` | some donation's current evidence has waited more than 10 minutes for an evaluation (0084); the payout gate is closed for its provider meanwhile. Once per hour; `critical` | `evaluation_backlog` | `donations`, `oldest` |
| `payment_evidence_unattributed` | `payments_reversals` | signed evidence no donation holds: Stripe evidence pending for more than an hour, Razorpay evidence for no donation, or inconsistent evidence (0084). Once per webhook event. `critical` for a dispute, `error` for a refund | `evidence_unattributed` | `webhook_event_id`, `evidence_kind`, `provider_ref`, `payment_id` |
| `payment_refund_evidence_overdue` | `payments_reversals` | OD-S01-2 (0084): a refund-queue item confirmed by an operator (or resolved as refunded) still has no signed refund evidence after 7 days. Once per queue item; `error` | `refund_evidence_overdue` | `refund_alert_id`, `provider`, `payment_id`, `donation_id` |
| `payment_payout_gate_closed` | `payments_reversals` | OD-5 (0084): the payout gate of a provider with paid V2 donations is closed (accounting not active, a stale or failed monitor run (per provider since 0088), an evaluation backlog, an unresolved mismatch event, or, for Stripe, a reconciler coverage gap since 0088 (`reconciler_gap`; 0084-0085 said `no_reconciler`)). No clearance lists that provider meanwhile. Once per provider, set of reasons and UTC day while it stays closed, and at once when the reasons change (a failed reversal-monitor run: once per hour); `critical` | `payout_gate_closed` | `provider`, `reasons` |
| `payment_reconciliation_mismatch` | `payments_reversals` | W4 C (0085): a signed Stripe `charge.refunded` snapshot of a paid V2 donation's PaymentIntent shows more refunded than its succeeded plus pending refund evidence, or another currency, for an hour (a missed refund webhook). The payout block `reconciliation_mismatch` applies at once, without that hour; the owner releases a harmless snapshot with a `payment_evidence_mismatch_resolutions` row. Once per PaymentIntent and refunded amount; `critical` | `reconciliation_mismatch` | `provider`, `payment_id`, `donation_id`, `snapshot_refunded`, `snapshot_currency` |
| `payment_early_fraud_warning` | `payments_reversals` | W4 C (0085): Stripe sent `radar.early_fraud_warning.created` (recorded as `ignored`; no block, evidence or money). Once per warning; `error` | `early_fraud_warning` | `provider`, `warning_id`, `payment_id`, `charge_id`, `donation_id` |
| `stripe_reconciliation_unmatched` | `payments_reversals` | W8 (0088): the Stripe reconciler listed a refund or dispute that no signed evidence of the same id covers (amount and currency), still unmatched at the next run. The donation's payout is blocked at once (`reconciler_unmatched`); signed evidence or an owner `stripe_reconciler_resolutions` row releases it. Once per finding; `critical` | `reconciliation_unmatched` | `provider`, `finding_id`, `evidence_kind`, `provider_ref`, `payment_id`, `provider_status`, `amount`, `currency`, `donation_id` |
| `stripe_expiry_unsignaled` | `payments_monitor` | W8 (0088): a V2 Stripe attempt is still pending 25 hours after creation and no signed completion or expiry arrived: the donor sees "pending". Once per session; `error` | `expiry_unsignaled` | `provider`, `session_id`, `order_id`, `donation_id` |
| `fx_settlement_conflict` | `ledger` | migration 0098 (A1), written only by `ledger_fx_settle` as the owner: a settled donation's evidence now shows different values, or two settled lines for one payment disagree. Raised by a manual settle and by every `ledger_fx_settle_pending` pass, which re-checks settled donations against newer evidence. Nothing is recorded or overwritten; the owner checks the settlement files. Once per donation and reason per day; severity `critical` | `refused_conflict` or `refused_evidence_conflict` | `donation_id`, `record_id` (a conflict with an existing record) |
| `settlement_sync_failed` | `settlement_sync` | migration 0099 (A5), written only by the settlement sync definers as the owner: a sync run for a provider ended in failure (the code says why, e.g. `auth` or `rejected`; `bad_request`: the database could neither store nor report a settlement it was sent). The watermark stays, so the next pass reads the same window again. Once a day per provider and code; `error` | the reason code | `kind`, `provider` |
| `settlement_sync_stale` | `settlement_sync` | migration 0099 (A5): the worker's watch found a provider with no successful sync for the longer of 24 hours and 3 times its interval, or none ever. Once a day per provider; `error` | `not_current` or `never_succeeded` | `kind`, `provider` |
| `settlement_discrepancy` | `settlement_sync` | migration 0099 (A5): a synced settlement did not reconcile (its total against its lines, or a line against the expected figure) or its report was refused (e.g. `bad_row`, `unknown_type`); the finding is kept in `ledger_settlement_discrepancies`, nothing is corrected. Once a day per settlement and code; `error` | the discrepancy code | `kind`, `provider`, `settlement_ref` |
| `alerts_rate_limited` | `alerts` | an alert kind went over its hourly rate (migration 0054): its further alerts that hour are not written | `rate_limited` | `limited_kind` |

- **Severity:** `error`, except `captured_without_donation`, `payment_capture_unfinalized`, `ledger_payout_blocked` and `fx_settlement_conflict` (`critical`), the reversal kinds of 0084 (as their rows say), a resolution (`info`) and `exchange_rates_owner_override` (`warning`).
- **What an alert holds:** only the kind, the source, a short code, database ids and timestamps. It never holds a donor name, a message, a token or a key.
- **Recording never fails the work:** if a job's alert cannot be written, the failure is logged and the job stays `failed` as before.
- **Payment holds:** the loop reads the hold from the health row that checkout writes. The payments code is not changed while the PAY-15 soak runs. `network_error` is transient (checkout answers 502), so it is never alerted. The loop remembers which creators were on hold at its last scan. After a worker restart, a hold that already has an alert with the same code is not alerted again.
- **Backups:** no backend code path reports a backup failure, so backups have no alert here. Backup and off-site failures stay with the host's systemd `OnFailure` units from the S0-6 monitoring work. Those units are installed on the server and are not in this repository.

Migration 9021 (financial reports) adds `report_not_reconciled` (critical: the figures do not reconcile with the
ledger; nothing was stored) and `report_opening_mismatch` (error: a month's opening differs from the previous month's
stored closing; nothing was stored), both written by the database, source `reports`.

## Delivery

```
HYPERCHAT_ALERT_DISCORD_CHANNEL_ID=        # unset (default): alerts are recorded only, nothing is sent
HYPERCHAT_DISCORD_BOT_TOKEN=               # the bots' token posts the message (the bots themselves may stay off)
HYPERCHAT_ALERT_POLL_SECONDS=30            # loop interval and retry backoff base (5..3600)
```

- **The bot token on DEV:** a systemd credential (`LoadCredential=discord-bot-token:...`, deploy/README.md "Alert bot token as a systemd credential (DEV)"), never `HYPERCHAT_DISCORD_BOT_TOKEN`. With the credential, an environment token beside it refuses the start. `HYPERCHAT_ALERT_DISCORD_BOT_ID` (optional) makes startup check with Discord (`GET /users/@me`) that the token is that bot's, and refuse otherwise (`wrong_bot`, exit 2). Production keeps the environment token until its own switch.
- **When it sends:** only when both the channel and the bot token are set. Delivery does not need `HYPERCHAT_BOTS_ENABLED`.
- **Where it runs:** `python -m app.alert_delivery` (`deploy/systemd/hyperchat-alert-delivery.service`, `hyperchat-prod-alert-delivery.service`), with `HYPERCHAT_DB_USER=hyperchat_alertdelivery` (it refuses any other role) and only the settings in `deploy/alert-delivery.env.example`. It runs as `hyperchat[-prod]-alerts` from its own root-owned copy of the release, `/opt/hyperchat[-prod]-alerts` (RG-1), which `deploy/tools/release-trees.sh` switches together with the API's; it never gets the API's group, `api.env` or the step-up socket (deploy/README.md "Process release trees"). Installing it on DEV or production is a separate owner go; until then alerts are recorded and listed, not sent.
- **Outside production:** the channel must also be on `HYPERCHAT_BOT_RECIPIENT_ALLOWLIST` (bots D13). Otherwise the process logs `not_allowlisted` and exits: nothing is sent.
- **The message:** one per alert, holding the environment, kind, source, severity, code, ids, time and alert id. Mentions are never parsed (`allowed_mentions: {parse: []}`).
- **Claiming:** each cycle claims the oldest undelivered alerts with `FOR UPDATE SKIP LOCKED` (`system_alert_claim`). Two delivery processes never send the same alert.
- **Outcomes:**

| Outcome | Recorded on the alert |
|---|---|
| sent | `notified_at` set |
| 429, 5xx, timeout or network error | the attempt is counted (`context.delivery_attempts`, `delivery_attempted_at`) and `delivery_error` is recorded. The next try waits `interval × 2^(attempts−1)`. |
| 401, 403, 404 or another 4xx | given up at once, with `delivery_error` |
| 5 attempts used | never sent again. It stays undelivered and listed. |

Delivery is at-least-once: if a message was sent but its `notified_at` write was lost, it is sent again.

## Reading alerts

`GET /api/v1/admin/alerts?kind=<any kind above>&delivered=true|false&limit&offset` is admins only and
`no-store`. It lists alerts newest first, with their delivery state. Alerts that are not delivered, including ones
that were given up, show `notified_at: null` and their `delivery_error`.

## Follow-up

- **A durable delivery job:** a job kind such as `alert_notify` needs a migration that widens `jobs_kind_check` (not on `main` yet). The PAY-15 verifier no longer blocks it: it accepts every head registered in `HEAD_DELTAS` (`backend/app/payments/verify.py`; 0034-0051 today), so that migration only registers its own head there in the same PR (a `no_payment_delta` entry, since `jobs` is not a verifier object).
- **A direct hold hook:** a hook in the payments health path could replace the scan of the health rows.
