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
The provider's signed event corrects the ledger. Only when it cannot be sent again may the owner record what the
provider shows (below; needs migration 0157).

| | Razorpay | Stripe |
|---|---|---|
| Found by | the payment monitor (0157): payout block `reconciler_unmatched` at once, alert `stripe_reconciliation_unmatched` (provider `razorpay`) at the next run; a change of an older refund or dispute within a day | the Stripe monitor, once its timer is installed: payout block `reconciler_unmatched` at once, alert `stripe_reconciliation_unmatched` at the next run |
| Repair | a replay through Razorpay support, within 15 days | resend the event: 15 days (Dashboard), 30 days (CLI) |
| Meanwhile | the payout stays blocked | the payout stays blocked |

1. Send every failed event of that refund or dispute again. Order and repetition do not matter.
2. Check `payment-integrity-report`: the refund or dispute is listed with its final status.
3. After the next ledger poster run (every 15 minutes) run `python -B -m app.ledger.check`; it connects as
   `hyperchat_readonly` and must report no violation.
4. A lost Stripe dispute (the bank decided for the donor) is held for the owner, not deducted: `docs/payments-api.md`
   §7, dispute mode `hold`.

### When the event cannot be sent again (Q92-G5, 0157)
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
   provider's total (`refund_total`), stay blocked. `not_authorized`: the session of the approval ended before the
   record was written; sign in and approve again.
5. Then steps 3 and 4 above: the ledger poster, `app.ledger.check`, and a Stripe dispute that is held.

**A Razorpay dispute that is `closed`** (migration 9159, a placeholder number) names no outcome. The donation is blocked
until two administrators, two different persons with their own passkeys, have said what it meant. When our messages do not
say `closed` clearly (one without a time, two in the same second, or a newer `open`), the owner's record above can make
it clear, also without a finding: Razorpay's answer and the monitor's latest listing, newer than our newest message, must
say exactly the same `closed`. That record frees nothing; the two people are still needed. A message without a time that
says something else, and a `closed` without a stated deduction, stay blocked.

If the event arrives after all, the newer of the two rules: an event the provider made after the owner's reading replaces
the record, an older one changes nothing. If both are from the same second, or the event has no time, and they disagree,
the donation is held (`H-CONFLICT`) until a newer event or record.

**`stripe_reconciler_resolutions` finishes no refund or dispute the provider still shows.** Only the database owner can
write it, once per finding. While the provider's latest listing shows the id, it has no effect on the payout block.
The Razorpay listing (Q92-G4) and the owner's record (Q92-G5) come in the same migration, so there is no deployment
with the first and without the second; the record replaces this table as the way to end a finding that is still listed,
and it never reads or reuses a resolution row.

A Razorpay event counts as evidence only for the payment it names and that payment's donation.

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

## What the Stripe monitor compares (needs migration 0153)
- Each run lists the new refunds and disputes, and again the refunds created in the last 50 days and the disputes of the
  last 180 days. If a listing fails, the run fails.
- A listed refund or dispute agrees only when the current signed evidence of its id is in exactly that state (same
  currency, at least that amount). Anything else is a finding: the donation's payout is blocked at once and alerted at the
  next run. Evidence whose signed events disagree (0071's `conflicting`) never agrees: only newer
  evidence or the owner's record (0157) ends that finding.
- Stripe's latest listed state of each id is kept (`stripe_reconciler_last_seen`). A finding ends when Stripe and the
  evidence agree again, and comes back if Stripe shows that state again. The payout block
  reads this table, so it carries 0097's payout fence: every write of it takes the payout lock shared.
- Run one Stripe monitor only: its timer starts one oneshot unit. Never start a second one, by hand or on another host.

## What the Razorpay monitor compares (needs migration 0157)
- As above, for Razorpay: the new refunds and disputes in every run, the older ones once a day.
- For both providers a dispute's deduction is compared too.
- Once a day it also reads, by id, the disputes that wait for two people and are too old to be listed (at most 50; the log
  line `disputes waiting for people not all read` says when some were not read). One that cannot be read stays blocked.
- The owner's record is refused for an answer without a usable `Date`, for refunds that do not add up to the total, and
  for a payment with 100 or more refunds (`too_many`); the payout stays blocked.
- The checks in the providers' test modes have not been run yet.

## Provider keys of the processes that read
No process here may change anything at a provider. Each reads through a client that sends nothing but a GET of a
listed path and refuses everything else before it is sent (`ReadOnlyRazorpayClient`, `ReadOnlyStripeClient`).

| Process | Stripe key | Razorpay key |
|---|---|---|
| Payment monitor and reconciler (`app.paymonitor`, OS user and database role `hyperchat_paymonitor`) | restricted `rk_` key with read rights only, credential `stripe-monitor-key` | the account's key |
| Owner's record of a lost refund or dispute (API, owner account and passkey) | restricted `rk_` key with read rights only, credential `stripe-evidence-key` (may be the same Dashboard key) | the account's key |

- **Stripe:** the `rk_` prefix proves the key is restricted, not that it can only read. Set the read rights in the
  Dashboard when the key is created; the client's own GET-only rule is the second guard.
- **Razorpay:** both processes use the GET-only client.
- **"Two sources"** (design section 2) means separate programs, OS users and database roles, not separate credentials. The
  monitor's role can only write findings; the owner's record is written only through a function that requires an open
  finding of the monitor with the same id, payment, amount, currency and status.
