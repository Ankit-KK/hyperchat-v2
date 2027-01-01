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
  `payment_capture_unfinalized` / `payment_monitor_failed`: the SEC-06 monitor's definers; `alert_rearmed` and
  `alert_acknowledged`: `system_alert_rearm` and `system_alert_acknowledge` (owner only).
- Only `hyperchat_alertdelivery` (deploy/postgres/roles.sql, mapped from its own OS user only) can claim an alert
  (`system_alert_claim`) and record the outcome (`system_alert_delivered`). `notified_at` is set once and never
  cleared. From migration 0107 it also claims and confirms summaries (`system_alert_claim_batch`,
  `system_alert_batch_delivered`).

## What is alerted

| Kind | Source | Written when | Code (`message`) | Ids (`context`) |
|---|---|---|---|---|
| `job_failed` | `worker` | a background job finishes `failed`: its attempts ran out, or it hit a permanent error | the job's reason code (`provider_auth`, `max_attempts`, ...) | `job_id`, `job_kind`, `dedupe_key` (the job's subject id) |
| `invite_failed` | `auto_invite` | an automatic creator invitation stopped: its fifth email failed, or the database refused it (step-up `active`; `docs/onboarding.md`) | the email failure code (`transient`, ...) or `stepup_refused` / `guard_refused` | `signup_id`, and `invite_id` after a failed email |
| `kyc_account_unavailable` | `kyc` | a creator owner's KYC start was refused because their Didit account cannot take a session (migration 0040, docs/kyc.md "Didit accounts") | `account_disabled`, `account_revoked`, `account_at_cap`, `no_account_available`, `account_key_missing`, `primary_workflow_mismatch` | `account`, `user_id` |
| `captured_without_donation` | `payments` | a signed `payment.captured` or `payment.authorized` webhook names an order V2 has no donation for: an unknown order, or an imported legacy order (never applied, NV3-1). Razorpay auto-captures, late-approved payments included, and V2 shares legacy's account, so a legacy order created before the cutover freeze can be paid afterwards. **The donor was charged and must be refunded by hand.** Written by the receive definer itself (migration 0053), as the owner, in the receive transaction (it commits or rolls back with the webhook's event row); also a signed `payment.captured` that failed on a mismatch. One alert per payment id (an advisory lock per payment id serialises the check and the insert; `payment.authorized` then `payment.captured`, and redeliveries, add nothing). Severity `critical` | `refund_required` | `payment_id`, `order_id`, `account`, `event_type`, `amount_paise`, `currency`, `donation_id` (only for an imported order) |
| `captured_without_donation_resolved` | `payments` | an admin marked one resolved: `POST /api/v1/admin/payments/captured-without-donation/{payment_id}/resolve` (admin + CSRF + passkey). Written only by `payment_capture_resolve` (0134), which takes the administrator from the approval. Append-only audit row; also delivered | the reason: `refunded` (needs the refund id), `not_charged` or `duplicate` | `payment_id`, `reason`, `actor_user_id`, `refund_id`, `grant_id` (from 0134) |
| `exchange_rates_refused` | `exchange_rates` | migration 0065 (F-1), written by the database only: `exchange_rates_record` refused a fetched version (a future, historical or older publication date, other rates for the newest date, an empty table, or a move of 10 % or more against the newest version or 15 % or more against the 7-day reference; docs/payments-api.md "Exchange rates"). The last good rates stay in use. Once a day per reason | the reason, e.g. `future_date`, `no_reference`, `moved_usd`, `anchor_moved_eur` | `rate_date`, `newest_id`, `reference_id` |
| `exchange_rates_recorded_move` | `exchange_rates` | a recorded version moved 5 % or more in some currency against the 7-day reference (0065); the rates are used, the owner checks the source. Each such version | `recorded_move` | `rate_id`, `reference_id` and the move per currency |
| `exchange_rates_fetch_failing` | `exchange_rates` | three failed fetches were reported since the last confirmed one (within a day) (0065). Once a day | the last failure, e.g. `http_503`, `unavailable` | `failures` |
| `exchange_rates_not_current` | `exchange_rates` | the newest version was last confirmed more than 3 days ago, or none exists; checked by the rates unit on each failure and by the worker hourly (0065). Donations go on at those rates until 0056's freshness rule refuses them. Once a day | `not_confirmed` or `no_rates` | `rate_id`, `rate_date`, `confirmed_at` |
| `exchange_rates_owner_override` | `exchange_rates` | the owner inserted a version with source `owner_override` (0065's audit trigger). Each override; severity `warning` | `owner_override` | `rate_id`, `rate_date`, `previous_id`, `by`, `operator` and the move |
| `ledger_payout_blocked` | `ledger` | a shadow payout evaluation for a creator was blocked (0075, OD-7): PAY-15 accounting not active, creator not active, an open KYC payout hold, an unmirrored reversal, a fee above 11 %, a voided line of an exported payout or a balance its records do not explain (0150: `exported_payout_voided`, `records_differ`, `debt_not_explained`, `written_off_too_much`; see `docs/payout-execution-gate.md`), or an evaluation error. The blocked row in `ledger_payout_instructions` keeps the evidence; no instruction is built until an evaluation succeeds. Also raised with the reason `pay15_hold` when a donation with a PAY-15 hold or an open dispute is withheld (OD-4 (a)): the rest of the creator's balance is still evaluated and the instruction records `held_inr_paise`. A foreign donation that only waits for its settlement raises nothing (0122). Once per creator and reason per day; severity `critical` | the reason, e.g. `ledger_behind` or `pay15_hold` | `streamer_id`, `instruction_id`, `detail` (SQLSTATE of an error), `held_inr_paise` |
| `creator_created` | `admin` | a creator was created: `POST /api/v1/admin/creators`, or an application approval (owner 2026-11-29, "Yes, alert me"), so the owner registers it in the payout system, which attributes payments by the order prefix. Best effort: a failed write is logged and the creator stands | `admin_create` or `application_approve` | `streamer_id`, `slug`, `name` (the public display name) and `order_prefix`. No personal data |
| `authority_changed` | `admin` | an admin changed a user's role, active state or linked creator (`PATCH /api/v1/admin/users/{id}`), or recovered a user's email (D11, `PUT /api/v1/admin/users/{id}/email`). The Discord copy is the off-server record `docs/backup-recovery.md` re-applies from after a whole-database restore. Best effort: a failed write is logged and the change stands | `user_updated` or `email_recovered` | `target_user_id`; for `user_updated` also `changed` and the new value of each changed field (`role`, `is_active`, `streamer_id`). Never an address |
| `payment_on_hold` | `payments` | a creator's `streamer_payment_health` row goes on hold, or its hold reason changes; a hold that clears and comes back is alerted again | `invalid_key` or `missing_key` | `streamer_id` |
| `payment_capture_unfinalized` | `payments_monitor` | SEC-06 (migration 0054, `app.paymonitor`): Razorpay lists a payment captured more than 15 minutes ago whose order has no donation here, or whose donation is not paid. Independent of the webhook. **The operator follows `docs/operations/lost-payment-webhooks.md`: delivery log, the provider's resend or replay, and only then the audited single-operator recovery (SEC-04).** Severity `critical`. Once per payment id, never again (and none once the donation is paid) | `capture_unfinalized` | `order_id`, `payment_id`, `account`. No donor data |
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
| `payment_payout_gate_closed` | `payments_reversals` | OD-5 (0084): the payout gate of a provider with paid V2 donations is closed (accounting not active, a stale or failed monitor run (per provider since 0088), an evaluation backlog, an unresolved mismatch event, or, a reconciler coverage gap (`reconciler_gap`; Stripe since 0088, Razorpay since 0157: the new refunds and disputes were not listed for 30 minutes, or the older ones for 48 hours; for both also after a restore mark, until everything was listed again)). No clearance lists that provider meanwhile. Once per provider, set of reasons and UTC day while it stays closed, and at once when the reasons change (a failed reversal-monitor run: once per hour); `critical` | `payout_gate_closed` | `provider`, `reasons` |
| `payment_reconciliation_mismatch` | `payments_reversals` | W4 C (0085): a signed Stripe `charge.refunded` snapshot of a paid V2 donation's PaymentIntent shows more refunded than its succeeded plus pending refund evidence, or another currency, for an hour (a missed refund webhook). The payout block `reconciliation_mismatch` applies at once, without that hour; the owner releases a harmless snapshot with a `payment_evidence_mismatch_resolutions` row. Once per PaymentIntent and refunded amount; `critical` | `reconciliation_mismatch` | `provider`, `payment_id`, `donation_id`, `snapshot_refunded`, `snapshot_currency` |
| `payment_early_fraud_warning` | `payments_reversals` | W4 C (0085): Stripe sent `radar.early_fraud_warning.created` (recorded as `ignored`; no block, evidence or money). Once per warning; `error` | `early_fraud_warning` | `provider`, `warning_id`, `payment_id`, `charge_id`, `donation_id` |
| `stripe_reconciliation_unmatched` | `payments_reversals` | W8 (0088): the Stripe reconciler listed a refund or dispute that no signed evidence of the same id covers (amount and currency), still unmatched at the next run. The donation's payout is blocked at once (`reconciler_unmatched`); signed evidence of the same state releases it. When the event can no longer be resent, the owner records the refund or dispute (0157; `docs/operations/lost-payment-webhooks.md`). An owner `stripe_reconciler_resolutions` row releases it only once Stripe no longer lists it (since 0157). Only evidence corrects the ledger. Since 0157 also for Razorpay (`provider` says which; the kind keeps its name), there only for a paid V2 donation. Once per finding; `critical` | `reconciliation_unmatched` | `provider`, `finding_id`, `evidence_kind`, `provider_ref`, `payment_id`, `provider_status`, `amount`, `currency`, `donation_id` |
| `stripe_expiry_unsignaled` | `payments_monitor` | W8 (0088): a V2 Stripe attempt is still pending 25 hours after creation and no signed completion or expiry arrived: the donor sees "pending". Once per session; `error` | `expiry_unsignaled` | `provider`, `session_id`, `order_id`, `donation_id` |
| `fx_settlement_conflict` | `ledger` | migration 0098 (A1), written by `ledger_fx_settle` and (0122) `ledger_fx_refund_settle`, as the owner, and since 0122 by `ledger_settlement_rematch`, which every settlement import, every sync of a settlement (one that stores no batch too) and every recorded receipt or correction ends with: a settled donation's evidence now shows different values, or two settled lines for one payment disagree. `refused_duplicate_evidence` (0122): one donation is in two settlements the provider confirmed, with the same amount; nothing is recorded or moved and the account is held. `refused_unresolved_evidence` (0122): the settlements of a donation contradicted each other, and one has stopped counting (failed, on hold, contradicted) without a verified bank receipt of the one left; or the provider does not call the one that dropped out failed; or a bank receipt of it was not corrected to a verified one of another settlement (an amount of zero does not count). The account stays held. Raised by a manual settle and by every `ledger_fx_settle_pending` pass, which re-checks settled donations against newer evidence. Nothing is overwritten; since 0122 the creator's whole account is held from payouts until the evidence agrees again (`fx_unreconciled`). `refused_refund_evidence` (0122): a refund is settled twice, or its recorded cost no longer matches or rests on evidence that no longer counts; its cost is not recorded. `evidence_withdrawn` (0122): the evidence of a final donation no longer counts (settlement failed, on hold, contradicted, receipt withdrawn); nothing is undone, the account is held. `refused_rate_limit` (0122): the settled amount, or a refund's cost, is further from the recorded rate than the owner's limit; nothing is recorded. **An evidence hold is alerted when the evidence is stored, with the final-shares switch off too** (`refused_conflict`, `refused_evidence_conflict`, `refused_duplicate_evidence`, `refused_unresolved_evidence`, `evidence_withdrawn`). While the switch is on the walker repeats it daily, except `refused_unresolved_evidence`, which the next change of the evidence repeats. `refused_rate_limit` and `refused_refund_evidence` come from a manual settle or the walker. The hold itself never needs the switch. The owner checks the settlement files. Once per donation, reason and evidence per day: a line that counts anew, or a new receipt where a receipt decides, is alerted again at once; severity `critical` | `refused_conflict`, `refused_evidence_conflict`, `refused_duplicate_evidence`, `refused_unresolved_evidence`, `refused_refund_evidence`, `evidence_withdrawn` or `refused_rate_limit` | `donation_id`, `record_id` (a conflict with an existing record), `match_id` and `receipt_id` (the newest evidence, 0122) |
| `settlement_sync_failed` | `settlement_sync` | migration 0099 (A5), written only by the settlement sync definers as the owner: a sync run for a provider ended in failure (the code says why, e.g. `auth` or `rejected`; `bad_request`: the database could neither store nor report a settlement it was sent). The watermark stays, so the next pass reads the same window again. Once a day per provider and code; `error` | the reason code | `kind`, `provider` |
| `settlement_sync_stale` | `settlement_sync` | migration 0099 (A5): the worker's watch found a provider with no successful sync for the longer of 24 hours and 3 times its interval, or none ever. Since 0156 only a provider the owner has switched on, counted from the later of its last success and its switching-on (`never_succeeded`: none since then). Once a day per provider; `error` | `not_current` or `never_succeeded` | `kind`, `provider` |
| `settlement_discrepancy` | `settlement_sync` | migration 0099 (A5): a synced settlement did not reconcile (its total against its lines, or a line against the expected figure) or its report was refused (e.g. `bad_row`, `unknown_type`); the finding is kept in `ledger_settlement_discrepancies`, nothing is corrected. Once a day per settlement and code; `error` | the discrepancy code | `kind`, `provider`, `settlement_ref` |
| `alert_acknowledged` | `alerts` | the owner acknowledged an alert nobody was sent (migration 0107, below); severity `warning` | `acknowledged` | `acknowledged_alert_id`, `acknowledged_kind`, `acknowledged_state`, `operator`, `reason` |
| `agency_commission_released` | `admin` | migration 0113, written only by `agency_commission_release` as the owner, in the transaction of the release: an administrator released held agency commission. One row per release, outside the hourly limit, so a release never exists without it. A failed delivery leaves the release as it is; the alert stays listed as undelivered | `agency_commission_released` | `agency_id`, `release_id`, `count` (never an amount) |
| `agency_payee_changed` | `admin` | migration 0133, written only by `agency_verification_record` as the owner, in its transaction: an agency that was verified before, revoked since or not, was verified again. One row per verification, outside the hourly limit. If nobody expected it, check the new details with the agency before anything is paid | `agency_payee_changed` | `agency_id`, `verification_id`, `previous_verification_id`, `changed` (names of the fields that differ, or `none`; never a value) |
| `alerts_rate_limited` | `alerts` | an alert kind went over its hourly rate (migration 0054): its further alerts that hour are not written | `rate_limited` | `limited_kind` |

- **Severity:** `error`, except `captured_without_donation`, `payment_capture_unfinalized`, `ledger_payout_blocked` and `fx_settlement_conflict` (`critical`), the reversal kinds of 0084 (as their rows say), a resolution (`info`) and `exchange_rates_owner_override` (`warning`).
- **What an alert holds:** only the kind, the source, a short code, database ids and timestamps. It never holds a donor name, a message, a token or a key.
- **Recording never fails the work:** if a job's alert cannot be written, the failure is logged and the job stays `failed` as before.
- **Payment holds:** the loop reads the hold from the health row that checkout writes. The payments code is not changed while the PAY-15 soak runs. `network_error` is transient (checkout answers 502), so it is never alerted. The loop remembers which holds it has alerted, each only after its alert was written: a hold over the hourly limit, or after a failed write, is tried again at the next scan. After a worker restart, a hold that already has an alert with the same code is not alerted again.
- **Backups:** no backend code path reports a backup failure, so backups have no alert here. Backup and off-site failures stay with the host's systemd `OnFailure` units from the S0-6 monitoring work. Those units are installed on the server and are not in this repository.

Migration 9159 (a placeholder number; two people for a closed Razorpay dispute) adds three kinds under `payments_reversals`,
written only by the database, with ids and never a name, an amount or a reason: `second_person_confirmed` (info: a second
administrator confirmed a report), `second_person_missing` (critical: a report waits and no other person can answer it; once
a day for each case) and `second_person_same` (critical: a later entry in the list of persons shows that both people of a
confirmation are one person).

Migration 0151 (financial reports) adds `report_not_reconciled` (critical: the figures do not reconcile with the
ledger, or real, test and unclassified do not add up to a total; nothing was stored) and `report_opening_mismatch` (error: a month's opening differs from the previous month's
stored closing; nothing was stored), both written by the database, source `reports`.

## Delivery

```
HYPERCHAT_ALERT_DISCORD_CHANNEL_ID=        # unset (default): alerts are recorded only, nothing is sent
HYPERCHAT_DISCORD_BOT_TOKEN=               # the bots' token posts the message (the bots themselves may stay off)
HYPERCHAT_ALERT_POLL_SECONDS=30            # loop interval and retry backoff base (5..3600)
```

- **The bot token on DEV:** a systemd credential (`LoadCredential=discord-bot-token:...`, deploy/README.md "Alert bot token as a systemd credential (DEV)"), never `HYPERCHAT_DISCORD_BOT_TOKEN`. With the credential, an environment token beside it refuses the start. `HYPERCHAT_ALERT_DISCORD_BOT_ID` (optional) makes startup check with Discord (`GET /users/@me`) that the token is that bot's, and refuse otherwise (`wrong_bot`, or `bot_check_rejected` for a refused token; exit 2). While Discord cannot be reached, the process stays up, sends nothing, logs a warning and asks again after 1 second, then twice as long each time, up to 5 minutes (or as long as a 429 asks for, at most an hour). The unit is active meanwhile; `check-alert-delivery.sh post` says whether the running process has passed the check. Production keeps the environment token until its own switch.
- **When it sends:** only when both the channel and the bot token are set. Delivery does not need `HYPERCHAT_BOTS_ENABLED`.
- **Where it runs:** `python -m app.alert_delivery` (`deploy/systemd/hyperchat-alert-delivery.service`, `hyperchat-prod-alert-delivery.service`), with `HYPERCHAT_DB_USER=hyperchat_alertdelivery` (it refuses any other role) and only the settings in `deploy/alert-delivery.env.example`. It runs as `hyperchat[-prod]-alerts` from its own root-owned copy of the release, `/opt/hyperchat[-prod]-alerts` (RG-1), which `deploy/tools/release-trees.sh` switches together with the API's; it never gets the API's group, `api.env` or the step-up socket (deploy/README.md "Process release trees"). Installing it on DEV or production is a separate owner go; until then alerts are recorded and listed, not sent.
- **Outside production:** the channel must also be on `HYPERCHAT_BOT_RECIPIENT_ALLOWLIST` (bots D13). Otherwise the process logs `not_allowlisted` and exits: nothing is sent.
- **The message:** one per alert (summaries: below), holding the environment, kind, source, severity, code, ids, time and alert id. Mentions are never parsed (`allowed_mentions: {parse: []}`).
- **One message at a time (migration 0107):** a claim locks the single row of `alert_delivery_state`, so two delivery processes never send the same alert. Messages are at least one second apart. The migration leaves that table empty; the first claim creates the row.

### When the channel fails (migration 0107, ALERT-1)

A failed send is the channel's fault, never the alert's. Before 0107 each alert had five tries in about 7.5 minutes, or one for a 4xx, and was then lost.

| Discord's answer | What happens |
|---|---|
| accepted (any 2xx, even with an answer that cannot be read) | `notified_at` set |
| 401, 403, 404, 429, 5xx, timeout, network error | recorded on the alert (`delivery_attempts`, `delivery_attempted_at`, `delivery_error`) and on the channel. Everything waits `interval × 2^n`, at most 15 minutes, and as long as a 429 asks for (`not_before`, at most an hour; it holds for every delivery process and after a restart). Then one alert is tried: critical first, then the least tried |
| another 4xx (the text is refused) | sent once more as a fixed short text with the alert id (`delivery_note: shortened`). Refused too: the channel's fault, as above |

- **Critical alerts** are always sent one by one, however many wait. The database refuses a critical alert in a summary.
- **Other alerts:** two or more of one kind that waited over 10 minutes share one summary with the count, the oldest and newest time and the first 20 ids (`delivery_note: summary`). Each stays listed under its own id.
- **After an outage of 5 minutes or more** one notice says how long it lasted, how many alerts are still to send, and how many need manual resolution or expired.
- **After 7 days** of a failing channel (or of the alert's own failed tries), `context.delivery_state` says what became of it. A stopped delivery process alone ends nothing: what waited is sent when it runs again.

| `delivery_state` | Meaning |
|---|---|
| `needs_manual_resolution` | a critical alert. It stays open, `notified_at` stays null and `payment_launch_readiness` keeps failing. When delivery works again it is announced on its own, marked ACTION NEEDED (`delivery_announced_at`); that resolves nothing. Only `system_alert_acknowledge` ends it |
| `expired` | any other alert. Not sent again, still listed as undelivered |
| `given_up_before_upgrade` | 0054 had given it up before 0107 was installed. Not sent again, still listed; a critical one still counts for readiness |

**The admin banner** (every admin screen, from `GET /api/v1/admin/alert-delivery`) names every critical alert that
nothing will send any more and nobody acknowledged (`critical_unsendable`): one that reached nobody for 7 days, one 0054
gave up on before 0107 (five failed tries, or one refused try), and an old row without a `kind` or with no context.
It is counted with `system_alert_delivery_status`, the same rule as the list and readiness, so they cannot disagree.
A non-critical one raises no banner. An acknowledgement ends it.

**Owner actions** (through the migrator; no role holds EXECUTE; each writes an audit alert with the operator and reason):
- `SELECT public.system_alert_acknowledge(<alert id>, '<operator>', '<reason, 10-200 characters>')` ends an open alert whose delivery ended: readiness no longer counts it as undelivered and shows it in `alerts_acknowledged`. It changes only the delivery record (`delivery_acknowledged_at`, `_by`, `_reason`). It never closes or hides a refund case, a hold or any other record; those have their own actions.
- `SELECT public.system_alert_rearm(...)` sends an `expired` or `given_up_before_upgrade` alert again. Its earlier attempts, error and end stay in `delivery_history`. A `needs_manual_resolution` alert cannot be re-armed.

**Nothing removes an alert.** No runtime role may delete one, no function does, and a status change keeps the delivery record: attempts, first and last try, last error, why it ended, and who resolved it.

Delivery is at-least-once: if a message was sent but its result was lost, that one message is sent again.

**Order of installation:** the migration first. The delivery process of an earlier release works on it (a backlog then goes out one by one, without summaries or notices); the new process needs it.

## Reading alerts

`GET /api/v1/admin/alerts?kind=<any kind above>&delivered=true|false&limit&offset` is admins only and
`no-store`. It lists alerts newest first, each with `delivery`. The admin screen shows only that and computes nothing.

| `delivery.status` | Meaning |
|---|---|
| `pending_delivery` | never tried |
| `scheduled_retry` | tried and failed (`last_error`); `next_attempt_at` is when delivery may try again. One alert is tried then, the others follow once it works |
| `delivered` | Discord accepted it, alone or in a summary |
| `manual_resolution_required` | nothing will resolve it by itself; `ended_because` is its `delivery_state` (null: an old row without a kind) |
| `manually_resolved` | `resolved_by`, `resolved_at` and `resolved_reason` of `system_alert_acknowledge` |

`public.system_alert_delivery_status` decides the status. The claim, the 7-day step, the acknowledgement,
`payment_launch_readiness` and this list all use it. `public.alert_next_attempt_at` gives the time, and the claim waits
for the same one.

**Two different resolutions.** `delivery` is about the Discord message only. Recording a captured payment as refunded,
not charged or duplicate (`payment_capture_resolve`, Operations, Payments) closes the payment case and leaves the delivery
status alone. `system_alert_acknowledge` closes the delivery and leaves the payment case open. An undelivered critical
alert about a refund needs both.

## Follow-up

- **A durable delivery job:** a job kind such as `alert_notify` needs a migration that widens `jobs_kind_check` (not on `main` yet). The PAY-15 verifier no longer blocks it: it accepts every head registered in `HEAD_DELTAS` (`backend/app/payments/verify.py`; 0034-0051 today), so that migration only registers its own head there in the same PR (a `no_payment_delta` entry, since `jobs` is not a verifier object).
- **A direct hold hook:** a hook in the payments health path could replace the scan of the health rows.
