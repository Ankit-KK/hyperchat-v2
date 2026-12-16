# Lost payment webhooks: what the operator does

**Proposed procedure (Q-92, 2026-12-16); the gaps below are open and need the owner's decision.** For payment, refund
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
   **For Razorpay refunds and disputes this log is the only place that shows them** (gap 1).
4. Compare with what arrived, as the API's service user with the release venv, read-only:
   `python -B -m app.cli payment-reconcile` (Razorpay payments) and
   `python -B -m app.cli payment-integrity-report` (refunds and disputes of both providers).

## 2. A lost payment
| | Razorpay | Stripe |
|---|---|---|
| Found by | alert `payment_capture_unfinalized` (15 minutes to 3 days old); `payment-reconcile` (up to 7 days) | alert `payment_capture_unfinalized` |
| First choice | wait for the automatic retry, or ask support for a replay | resend the event |
| Otherwise | the recovery command | the recovery command |

1. **Before recovering a Razorpay payment, open it in the Razorpay Dashboard. If anything was refunded or it is
   disputed, do not run the command** (gap 2): get the events replayed instead. For Stripe the command checks this.
2. Run it as **root** with the release venv; it asks for the order id to be typed out:
   ```
   python -B -m app.payments.recover --env-file /etc/hyperchat/api.env --order <our order id> \
       --operator <label> --reason "<delivery log checked, replay tried, why>"
   ```
   For Stripe add `--provider stripe --key-file <root-only file with the recovery's read-only rk_ key>`.
   It reads as `hyperchat_readonly` and writes as `hyperchat_payrecovery`. In production the file is
   `/etc/hyperchat-prod/api.env`.
3. Read the answer:
   - exit 0, `recovered` or `already_paid` (the webhook was faster): done;
   - exit 2, `payment_status_success`: it was already paid when you started; nothing was written;
   - exit 1, `evidence_present` or `charge_refunded_or_disputed`: a refund or dispute exists. Only the replayed
     capture event completes this payment;
   - anything else: nothing was written; `docs/payments-api.md` §6a.

Running it twice, or while the webhook arrives, completes the payment once.

## 3. A lost refund or dispute
**There is no recovery command for these.** Nothing but the provider's signed event corrects the ledger.

| | Razorpay | Stripe |
|---|---|---|
| Found by | **nothing automatic** (gap 1). `payment-integrity-report` shows `missing_refund_evidence` only if a later refund or dispute event of the same payment arrives | the Stripe monitor, once its timer is installed: payout block `reconciler_unmatched` at once, alert `stripe_reconciliation_unmatched` at the next run |
| Repair | a replay through Razorpay support, within 15 days | resend the event: 15 days (Dashboard), 30 days (CLI) |
| Meanwhile | **the payout is not blocked**: keep the creator out of any payout by hand | the payout stays blocked |

1. Send every failed event of that refund or dispute again. Order and repetition do not matter.
2. Check `payment-integrity-report`: the refund or dispute is listed with its final status.
3. After the next ledger poster run (every 15 minutes) run `python -B -m app.ledger.check`; it connects as
   `hyperchat_readonly` and must report no violation.
4. A lost Stripe dispute (the bank decided for the donor) is held for the owner, not deducted: `docs/payments-api.md`
   §7, dispute mode `hold`.

**Do not use `stripe_reconciler_resolutions` to finish a real refund or dispute.** Only the database owner can write
it, once per finding. It removes the payout block and the ledger keeps the full amount (gap 3). It is for a finding
that the owner has checked to be harmless.

## Open gaps
1. **Razorpay refunds and disputes that never arrive are not detected** and do not block the payout.
2. **The Razorpay recovery command ignores `amount_refunded`.** If the payment and its partial refund were both lost,
   it credits the full amount. (A fully refunded payment is refused: it is no longer `captured`.)
3. **A refund or dispute that can no longer be resent cannot be recorded** for either provider.
4. **A Stripe refund that first succeeds and then fails:** if the second event is lost, the monitor does not notice;
   it compares the id and the amount, not the status.
