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
| `alerts_rate_limited` | `alerts` | an alert kind went over its hourly rate (migration 0054): its further alerts that hour are not written | `rate_limited` | `limited_kind` |

- **Severity:** `error`, except `captured_without_donation`, `payment_capture_unfinalized` and `ledger_payout_blocked` (`critical`), a resolution (`info`) and `exchange_rates_owner_override` (`warning`).
- **What an alert holds:** only the kind, the source, a short code, database ids and timestamps. It never holds a donor name, a message, a token or a key.
- **Recording never fails the work:** if a job's alert cannot be written, the failure is logged and the job stays `failed` as before.
- **Payment holds:** the loop reads the hold from the health row that checkout writes. The payments code is not changed while the PAY-15 soak runs. `network_error` is transient (checkout answers 502), so it is never alerted. The loop remembers which creators were on hold at its last scan. After a worker restart, a hold that already has an alert with the same code is not alerted again.
- **Backups:** no backend code path reports a backup failure, so backups have no alert here. Backup and off-site failures stay with the host's systemd `OnFailure` units from the S0-6 monitoring work. Those units are installed on the server and are not in this repository.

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
