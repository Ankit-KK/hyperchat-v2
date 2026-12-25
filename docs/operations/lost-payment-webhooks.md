# Lost payment webhooks: what the operator does

**Proposed procedure (Q-92, 2026-12-16).** For payment, refund
and dispute webhooks that never reached the database, for example while `payment_webhook_events` was locked. Tests:
`backend/tests/payments/test_webhook_lock_recovery_db.py`.

A delivery that fails on a lock answers 500 and leaves no row. The same event is processed normally when it comes
again, and a second copy answers `duplicate`. So **the repair is always the provider's own signed event. Never write
a payment, refund, dispute or ledger row by hand.**

## How long the provider keeps trying
From the providers' public documentation, read 2026-12-16; not tested against a live account.

| | Razorpay | Stripe |
|---|---|---|
| Automatic retries | 24 hours from the event's creation | up to 3 days (live mode) |
| After that | **the webhook is disabled** and an e-mail is sent; someone must enable it in the Dashboard. Whether events from the disabled time are sent later is not stated | that event is not sent again |
| Sending one event again | only through Razorpay support (Dashboard > Help > Technical Support > Webhooks/API), for an event of the last 15 days; no bulk replay, no resend button documented | Dashboard, *Resend*: 15 days. `stripe events resend <event id> --webhook-endpoint=<endpoint id>`: 30 days |
| Answer expected within | 5 seconds | not stated |

Our own limit is 15 seconds (`statement_timeout` of `hyperchat_app`), so Razorpay can count a delivery as failed that
we complete afterwards. Its next attempt answers `duplicate`; nothing is counted twice.

## 1. Stop the cause, then look
1. End the lock or the outage first.
2. Check that the webhook is still enabled at the provider, and enable it if not (an owner's action).
3. In the provider's delivery log, list the failed deliveries: event type, payment id, refund or dispute id, time.
   For refunds and disputes always start from this log.
4. Compare with what arrived, as the API's service user with the release venv, read-only:
   `python -B -m app.cli payment-reconcile` (Razorpay payments) and
   `python -B -m app.cli payment-integrity-report` (refunds and disputes of both providers).

## 2. A lost payment
| | Razorpay | Stripe |
|---|---|---|
| Found by | alert `payment_capture_unfinalized` (15 minutes to 3 days old); `payment-reconcile` (up to 7 days) | alert `payment_capture_unfinalized` |
| First choice | wait for the automatic retry, or ask support for a replay | resend the event |
| Otherwise | the recovery command | the recovery command |

1. **Before recovering a payment, open it in the provider's Dashboard. If it is refunded or disputed, do not run the
   command:** get its events sent again instead.
2. Run it as **root** with the release venv; it asks for the order id to be typed out:
   ```
   python -B -m app.payments.recover --env-file <the environment's api.env> --order <our order id> \
       --operator <label> --reason "<delivery log checked, replay tried, why>"
   ```
   For Stripe add `--provider stripe --key-file <root-only file with the recovery's read-only rk_ key>`.
   It reads as `hyperchat_readonly` and writes as `hyperchat_payrecovery`.
3. Read the answer:
   - exit 0, `recovered` or `already_paid` (the webhook was faster): done;
   - exit 2, `payment_status_success`: it was already paid when you started; nothing was written;
   - exit 2, `payment_refunded` (Razorpay): something was refunded. Only the replayed events complete this payment;
   - exit 1, `evidence_present` or `charge_refunded_or_disputed`: a refund or dispute exists. Only the replayed
     capture event completes this payment;
   - anything else: nothing was written; `docs/payments-api.md` §6a.

Running it twice, or while the webhook arrives, completes the payment once.

## 3. A lost refund or dispute
The provider's signed event corrects the ledger. The recovery command is for payments only.

| | Razorpay | Stripe |
|---|---|---|
| Look at | the provider's delivery log, then `payment-integrity-report` | the provider's delivery log, then `payment-integrity-report` and the alert `stripe_reconciliation_unmatched` |
| Repair | a replay through Razorpay support, within 15 days | resend the event: 15 days (Dashboard), 30 days (CLI) |

**While the event of any refund or dispute is missing, for either provider, keep that creator out of every payout.**
Continue only when steps 2 and 3 are done.

1. Send every failed event of that refund or dispute again. Order and repetition do not matter.
2. Check `payment-integrity-report`: the refund or dispute is listed with its final status.
3. After the next ledger poster run (every 15 minutes) run `python -B -m app.ledger.check`; it connects as
   `hyperchat_readonly` and must report no violation.
4. A lost Stripe dispute (the bank decided for the donor) is held for the owner, not deducted: `docs/payments-api.md`
   §7, dispute mode `hold`.

Use `stripe_reconciler_resolutions` only for a finding that the owner has checked to be harmless, never to finish a
real refund or dispute. Only the database owner can write it, once per finding.
