# Recording the expiry of overdue payout batches

Migration 0142, owner decision 2026-12-23. **Every execution on DEV or production needs its own approval.** There is no
timer, no API route and no button, and none may be added without a separate decision.

## What it is for

A batch that is not exported within its window (3 days, or the shorter time the owner recorded) can no longer be approved,
manifested or exported. The payout run records that as `expired`. While every provider's payout gate is closed the run does
nothing at all, so an overdue batch keeps reading as open. This command records the expiry alone, with closed gates too.

## What it does with the money: nothing

**The amounts of an expired batch stay held.** They remain deducted from each creator's payable balance until the next
approved payout run while a gate is open. That run gives each amount back once, and only then can it be in a new batch.

- **Not lost:** the run looks for every expired batch whose amounts are still held, whenever it expired.
- **Not counted twice:** an instruction can be voided only once, and a payout figure deducts every instruction that is not
  voided.
- **It can last long:** as long as the gates stay closed. The creators' figures are too low for that time.
- **No way back:** an expired batch cannot be rejected any more. A rejection gives the amounts back at once. If the owner
  wants that, the owner must reject the batch **before** the expiry is recorded.

It pays nothing, writes no ledger entry, opens or closes no gate, and produces no manifest or export.

## Who runs it

The operator, on the database server, with a login that may act as `hyperchat_ledger`. That role cannot log in itself, and
**no such login exists today**. So nobody can run this command or the payout run until the owner approves that login.

## Steps

1. **Approval:** the owner's written go, naming the environment.
2. **After a restore, stop:** first do the payout rows of `../backup-recovery.md` ("After every whole-database restore"). A
   batch exported after the backup reads as not exported, and would wrongly be recorded as expired.
3. **Look first**, as `root` with `psql -X -v ON_ERROR_STOP=1 -p <port> -d <database> -U hyperchat_readonly`:

   ```sql
   SELECT b.id, b.built_at, m.recorded_at AS manifested_at
     FROM public.ledger_payout_batches b
     LEFT JOIN public.ledger_payout_batch_events m ON m.batch_id = b.id AND m.event = 'manifested'
    WHERE COALESCE(m.recorded_at, b.built_at) < now() - COALESCE(
              (SELECT r.batch_expiry FROM public.ledger_payout_approval_policy r WHERE r.effective_from <= now()
                ORDER BY r.effective_from DESC LIMIT 1), interval '3 days')
      AND NOT EXISTS (SELECT 1 FROM public.ledger_payout_batch_events e
                       WHERE e.batch_id = b.id AND e.event IN ('rejected', 'expired', 'exported'))
    ORDER BY b.id;
   ```

   Show the list to the owner: reject any of them instead?
4. **Run**, from `<release>/backend`, with `HYPERCHAT_LEDGER_DSN` set as for the payout run:

   ```sh
   python -B -m app.payments.payouts expire
   ```

   It takes no batch, time or reason. The database decides by its own clock and the recorded rule.
5. **Check:** the number it prints equals the number of rows in step 3, unless a batch became overdue or ended in between.
   The query of step 3 now returns nothing.

## If it fails

| What you see | Meaning | What to do |
|---|---|---|
| exit 0, `recorded: 0` | nothing is overdue | nothing |
| exit 2, `refused: another payout action ... is in progress` | the payout lock was busy for 5 seconds | nothing was written; try again later |
| exit 2, `HYPERCHAT_LEDGER_DSN is not set` | no login given | see "Who runs it" |
| any other error | the whole step was undone, no event was written | keep the message, do not repeat blindly, tell the owner |

Running it again is safe: a batch gets one ending only.

## Evidence

Each expiry is one row in `ledger_payout_batch_events`: `event` = `expired`, `recorded_at`, `recorded_by` (the database
login), and no administrator, because nobody decided it. Nobody can change or delete the row. Keep the printed number, the
list of step 3 and the owner's approval with it.

**Amounts still held by expired batches**, until the next run (as `hyperchat_readonly`):

```sql
SELECT l.batch_id, count(*) AS creators, sum(l.amount_inr_paise) AS held_inr_paise
  FROM public.ledger_payout_batch_events e
  JOIN public.ledger_payout_batch_lines l ON l.batch_id = e.batch_id AND l.excluded_reason IS NULL
 WHERE e.event = 'expired'
   AND NOT EXISTS (SELECT 1 FROM public.ledger_payout_instruction_voids v WHERE v.instruction_id = l.instruction_id)
 GROUP BY l.batch_id ORDER BY l.batch_id;
```

After the next run with an open gate it returns nothing.

## Taking the migration back

The downgrade refuses while this second query returns a row: the earlier payout run would never give those amounts back.
