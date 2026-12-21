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
   **For Razorpay refunds and disputes this log is the only place that shows them** (Q92-G4).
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
   disputed, do not run the command** (Q92-G3): get the events replayed instead. For Stripe the command checks this.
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
| Found by | **nothing automatic** (Q92-G4). `payment-integrity-report` shows `missing_refund_evidence` only if a later refund or dispute event of the same payment arrives | the Stripe monitor, once its timer is installed: payout block `reconciler_unmatched` at once, alert `stripe_reconciliation_unmatched` at the next run |
| Repair | a replay through Razorpay support, within 15 days | resend the event: 15 days (Dashboard), 30 days (CLI) |
| Meanwhile | **the payout is not blocked**: keep the creator out of any payout by hand | the payout stays blocked |

1. Send every failed event of that refund or dispute again. Order and repetition do not matter.
2. Check `payment-integrity-report`: the refund or dispute is listed with its final status.
3. After the next ledger poster run (every 15 minutes) run `python -B -m app.ledger.check`; it connects as
   `hyperchat_readonly` and must report no violation.
4. A lost Stripe dispute (the bank decided for the donor) is held for the owner, not deducted: `docs/payments-api.md`
   §7, dispute mode `hold`.

**Do not use `stripe_reconciler_resolutions` to finish a real refund or dispute.** Only the database owner can write
it, once per finding. It removes the payout block and the ledger keeps the full amount (Q92-G5). It is for a finding
that the owner has checked to be harmless.

## Fixed in the 0128 draft (migration 9022; not merged, not deployed)
These hold only once 0128 is merged and deployed; until then the gap stands on every environment.

- **Q92-G6: a Stripe refund that first succeeds and then fails.** If the second event was lost, the monitor did not
  notice: it compared the id and the amount, not the status, and the creator was paid too little. Now:
  * each run also lists again the refunds created in the last 50 days and the disputes of the last 180 days, so a
    later change of an older object is seen (this listing is not coverage; if it fails, the run fails);
  * a listed refund or dispute is known only when the current signed evidence of its id is in exactly that state
    (same currency, at least that amount). Any other state, an older one too, is a finding: the donation's payout is
    blocked at once and alerted at the next run. Evidence whose signed events disagree (0071's `conflicting`, for
    example two amounts for one refund) never agrees: only the owner's resolution ends that finding;
  * Stripe's latest listed state of each id is kept (`stripe_reconciler_last_seen`). A finding ends when Stripe and
    the evidence agree again, or when the owner resolves it, and comes back if Stripe shows that state again. The
    payout block reads this table, so it carries 0097's payout fence: every write of it takes the payout lock shared;
  An object older than its window is not listed again; a change after that is not seen. Only the latest listing is
  kept, so a listing fetched out of order could overwrite a newer state. The recording function takes an advisory
  lock, which orders the writes but not the fetches from Stripe before them; runs do not overlap only because one
  systemd timer starts one oneshot unit, which is not started again while it still runs. Never run a second Stripe
  monitor (by hand or on another host) at the same time. Tests:
  `test_a_stripe_refund_that_failed_after_it_succeeded_is_found_when_that_event_is_lost`,
  `test_a_final_status_that_never_arrives_keeps_the_payout_blocked`,
  `test_w8_an_older_refund_that_failed_after_it_succeeded_is_listed_again_and_found`,
  `test_w8_a_changed_listing_hands_the_block_from_finding_to_finding_and_a_resolution_stays`,
  `test_w8_a_finding_blocks_at_once_alerts_at_the_next_run_and_only_covering_evidence_or_the_owner_releases`.

## Open gaps
Each was shown by a test on PostgreSQL 17 (2026-12-16). Those tests are marked as expected failures with the same
number, so **CI is green while these gaps are open.** Remove an entry only together with its fix.

- **Q92-G3: Razorpay recovery credits too much.** If the payment and its partial refund were both lost, the recovery
  command credits the full amount; it does not read `amount_refunded`. (A fully refunded payment is no longer
  `captured` and is refused.) Fix proposed in PR 406. Test: `test_recovery_of_a_payment_whose_partial_refund_was_lost_too`.
- **Q92-G4: a Razorpay refund or dispute that never arrives is not detected** and does not block the payout. Tests:
  `test_a_refund_or_dispute_that_is_never_redelivered_is_found`,
  `test_a_later_signed_event_shows_a_lost_razorpay_refund_in_the_report_only`.
- **Q92-G5: a refund or dispute that can no longer be resent cannot be recorded,** for either provider. For Stripe the
  owner's release then opens the payout with the ledger still at the full amount. Tests:
  `test_a_refund_or_dispute_whose_event_cannot_be_resent_can_be_recorded`,
  `test_the_owners_release_of_a_stripe_finding_does_not_hide_an_unrecorded_refund`.

## Provider keys of the processes that read (Q-106, 0128 being built)
No process here may change anything at a provider. Each reads through a client that sends nothing but a GET of a
listed path and refuses everything else before it is sent (`ReadOnlyRazorpayClient`, `ReadOnlyStripeClient`).

| Process | Stripe key | Razorpay key |
|---|---|---|
| Payment monitor and reconciler (`app.paymonitor`, OS user and database role `hyperchat_paymonitor`) | restricted `rk_` key with read rights only, credential `stripe-monitor-key` | the account's key |
| Owner's record of a lost refund or dispute (API, owner account and passkey; being built) | restricted `rk_` key with read rights only, credential `stripe-evidence-key` (may be the same Dashboard key) | the account's key |

- **Stripe:** the `rk_` prefix proves the key is restricted, not that it can only read. The read rights are set in the
  Dashboard when the key is created; the client's own GET-only rule is the second guard.
- **Razorpay has no read-only key.** Both processes hold the one key that can also create orders and refunds. The
  client refuses any other request, but a fault elsewhere in the same process that opens its own connection with that
  key is not stopped by it. This is the remaining risk.
- **What "two sources" still means** (design section 2): the monitor and the owner's record are separate programs with
  separate OS users and database roles. The monitor's role can only write findings; the owner's record is written only
  through a function that requires an open finding of the monitor with the same id, payment, amount, currency and
  status. A fault in the API process alone cannot invent a refund. **It does not mean separate credentials:** with
  Razorpay, and with Stripe if one Dashboard key is used for both, one leaked key serves both.
