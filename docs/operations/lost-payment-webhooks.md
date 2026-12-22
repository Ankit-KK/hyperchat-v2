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
4. Compare with what arrived, as the API's service user with the release venv, read-only:
   `python -B -m app.cli payment-reconcile` (Razorpay payments) and
   `python -B -m app.cli payment-integrity-report` (refunds and disputes of both providers).

## 2. A lost payment
| | Razorpay | Stripe |
|---|---|---|
| Found by | alert `payment_capture_unfinalized` (15 minutes to 3 days old); `payment-reconcile` (up to 7 days) | alert `payment_capture_unfinalized` |
| First choice | wait for the automatic retry, or ask support for a replay | resend the event |
| Otherwise | the recovery command | the recovery command |

1. **Before recovering a Razorpay payment, open it in the Razorpay Dashboard. If it is disputed, do not run the
   command:** Razorpay's payment does not say so. Get the events replayed instead. The command itself refuses a payment
   with any refund (both providers), and for Stripe a disputed one.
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
   - exit 2, `payment_refunded` (Razorpay): something was refunded. Only the replayed events complete this payment;
   - exit 1, `evidence_present` or `charge_refunded_or_disputed`: a refund or dispute exists. Only the replayed
     capture event completes this payment;
   - anything else: nothing was written; `docs/payments-api.md` §6a.

Running it twice, or while the webhook arrives, completes the payment once.

## 3. A lost refund or dispute
The provider's signed event corrects the ledger. Only when it cannot be sent again may the owner record what the
provider shows (below; migration 9023, not merged or deployed yet).

| | Razorpay | Stripe |
|---|---|---|
| Found by | the payment monitor (9023): payout block `reconciler_unmatched` at once, alert `stripe_reconciliation_unmatched` (provider `razorpay`) at the next run; a change of an older refund or dispute within a day | the Stripe monitor, once its timer is installed: payout block `reconciler_unmatched` at once, alert `stripe_reconciliation_unmatched` at the next run |
| Repair | a replay through Razorpay support, within 15 days | resend the event: 15 days (Dashboard), 30 days (CLI) |
| Meanwhile | the payout stays blocked | the payout stays blocked |

1. Send every failed event of that refund or dispute again. Order and repetition do not matter.
2. Check `payment-integrity-report`: the refund or dispute is listed with its final status.
3. After the next ledger poster run (every 15 minutes) run `python -B -m app.ledger.check`; it connects as
   `hyperchat_readonly` and must report no violation.
4. A lost Stripe dispute (the bank decided for the donor) is held for the owner, not deducted: `docs/payments-api.md`
   §7, dispute mode `hold`.

### When the event cannot be sent again (Q92-G5, 9023)
Only the recorded owner account (`ledger_payout_approval_policy`), signed in as an administrator with a passkey. There is
no admin page yet: the two requests are made from the owner's signed-in browser session.

1. Try the resend or the replay first, and wait for the payment monitor to list the refund or dispute (the finding).
2. `GET /api/v1/admin/payments/lost-reversals/<donation id>` reads the payment, all its refunds and its disputes from the
   provider with a client that can only read, and shows them, what each would do (`recorded`, `to_record` or `waiting`),
   the ledger before and after, and `digest`. It writes nothing.
3. `POST` on the same path with that `digest` and a reason (20 to 500 characters), and the passkey approval
   `payment.reversal.record` (`docs/admin-stepup.md`). The provider is read again; a different answer is refused
   (`evidence_changed`) and must be reviewed again. A refusal records nothing and leaves the approval unused.
4. All open refunds and disputes of the payment are recorded together or not at all. The state is copied from the
   monitor's own finding and must equal the server's reading: `finding_missing` or `finding_differs` means: wait for the
   monitor's next run. A status this platform does not know (`not_understood`), or refunds that do not add up to the
   provider's total (`refund_total`), stay blocked.
5. Then steps 3 and 4 above: the ledger poster, `app.ledger.check`, and a Stripe dispute that is held.

If the event arrives after all, the newer of the two rules: an event the provider made after the owner's reading replaces
the record, an older one changes nothing. If both are from the same second, or the event has no time, and they disagree,
the donation is held (`H-CONFLICT`) until a newer event or record.

**`stripe_reconciler_resolutions` finishes no refund or dispute the provider still shows.** Only the database owner can
write it, once per finding. While the provider's latest listing shows the id, it has no effect on the payout block.
The Razorpay listing (Q92-G4) and the owner's record (Q92-G5) come in the same migration, so there is no deployment
with the first and without the second; the record replaces this table as the way to end a finding that is still listed,
and it never reads or reuses a resolution row.

**Refunds of payments that are not HyperChat V2's** (V1 payments on the same Razorpay account, or another product's) are
stored as findings without an alert or a payout block, and do not affect the payout gate. The database owner counts them:
```sql
SELECT count(*) FROM public.stripe_reconciler_findings f WHERE f.provider = 'razorpay' AND NOT EXISTS (SELECT 1 FROM
  public.donations d WHERE d.provider_payment_id = f.provider_payment_id AND d.legacy_source_table IS NULL
  AND d.payment_account IS NOT NULL AND d.provider_order_id IS NOT NULL);
```
After a deployment the Razorpay payout gate stays closed while the listing catches up: one run (every 5
minutes) per day since the first paid V2 donation. That raises no alert of its own.

**After a restore** the database owner sets a mark, so that no payout opens before everything was listed again:
`docs/backup-recovery.md`, "After every whole-database restore".

## Fixed in the 0128 draft (migration 0128; not merged, not deployed)
These hold only once 0128 is merged and deployed; until then the gap stands on every environment.

- **Q92-G6: a Stripe refund that first succeeds and then fails.** If the second event was lost, the monitor did not
  notice: it compared the id and the amount, not the status, and the creator was paid too little. Now:
  * each run also lists again the refunds created in the last 50 days and the disputes of the last 180 days, so a
    later change of an older object is seen (this listing is not coverage; if it fails, the run fails);
  * a listed refund or dispute is known only when the current signed evidence of its id is in exactly that state
    (same currency, at least that amount). Any other state, an older one too, is a finding: the donation's payout is
    blocked at once and alerted at the next run. Evidence whose signed events disagree (0071's `conflicting`, for
    example two amounts for one refund) never agrees: only newer evidence or the owner's record (9023) ends that finding;
  * Stripe's latest listed state of each id is kept (`stripe_reconciler_last_seen`). A finding ends when Stripe and
    the evidence agree again, and comes back if Stripe shows that state again. The
    payout block reads this table, so it carries 0097's payout fence: every write of it takes the payout lock shared;
  An object older than its window is not listed again; a change after that is not seen. Only the latest listing is
  kept, so a listing fetched out of order could overwrite a newer state. The recording function takes an advisory
  lock, which orders the writes but not the fetches from Stripe before them; runs do not overlap only because one
  systemd timer starts one oneshot unit, which is not started again while it still runs. Never run a second Stripe
  monitor (by hand or on another host) at the same time. Tests:
  `test_a_stripe_refund_that_failed_after_it_succeeded_is_found_when_that_event_is_lost`,
  `test_a_final_status_that_never_arrives_keeps_the_payout_blocked`,
  `test_w8_an_older_refund_that_failed_after_it_succeeded_is_listed_again_and_found`,
  `test_w8_a_changed_listing_hands_the_block_from_finding_to_finding_and_a_resolution_ends_none`,
  `test_w8_a_finding_blocks_at_once_alerts_at_the_next_run_and_only_agreeing_evidence_releases`.

## Fixed in the 9023 draft (migration 9023, a placeholder number; not merged, not deployed)
**Both gaps stand on every environment until 9023 is merged and deployed.**

- **Q92-G4: a lost Razorpay refund or dispute was seen by nothing.** Now the monitor finds, blocks and alerts it. Tests:
  `test_a_refund_or_dispute_that_is_never_redelivered_is_found` and the Razorpay tests after it.
  A dispute's deduction is compared too, for both providers: a signed loss with another deduction than the provider
  shows now, or with none, is a finding, and the owner can record the provider's. A Stripe dispute last listed before
  9023 has no stored deduction and is not compared on it. Test:
  `test_a_lost_dispute_whose_signed_deduction_is_not_the_providers_blocks_and_can_be_recorded`.
- **Q92-G5: a refund or dispute that can no longer be resent could not be recorded,** for either provider, and the owner's
  release of a Stripe finding opened the payout with the ledger still at the full amount. Now section 3. Tests:
  `test_a_refund_or_dispute_whose_event_cannot_be_resent_can_be_recorded`,
  `test_the_owners_release_of_a_stripe_finding_does_not_hide_an_unrecorded_refund`, `test_lost_reversals_db.py`.
- Not checked against a real provider yet (only fakes): the `Date` header of the answers, what Razorpay's
  `amount_refunded` counts, and a dispute's deduction. The owner deferred the test-mode checks
  (2026-12-21). An answer without a usable `Date` or with refunds that do not add up to
  the total is refused, not recorded.
- A payment with 100 or more refunds cannot be recorded here (`too_many`); it stays blocked.

## Provider keys of the processes that read (Q-106, 0128 being built)
No process here may change anything at a provider. Each reads through a client that sends nothing but a GET of a
listed path and refuses everything else before it is sent (`ReadOnlyRazorpayClient`, `ReadOnlyStripeClient`).

| Process | Stripe key | Razorpay key |
|---|---|---|
| Payment monitor and reconciler (`app.paymonitor`, OS user and database role `hyperchat_paymonitor`) | restricted `rk_` key with read rights only, credential `stripe-monitor-key` | the account's key |
| Owner's record of a lost refund or dispute (API, owner account and passkey) | restricted `rk_` key with read rights only, credential `stripe-evidence-key` (may be the same Dashboard key) | the account's key |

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
