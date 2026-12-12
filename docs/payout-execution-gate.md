# Payout export and the execution gate

**Status: export only. Payout execution does not exist in HyperChat V2 and must stay impossible until the owner
separately approves it.** This page records what the export (migration 9007, placeholder number) does, what it
deliberately does not do, and what the later execution step needs before anyone may build it.

## What exists

A batch moves through these states (all in `ledger_payout_batch_events`):

```
walk -> open --approve (recorded owner)--> approved --manifest (shadow)--> manifested --export (recorded owner)--> exported
open | approved | manifested --reject--> rejected      open | approved | manifested --window (3 days max)--> expired
```

* `exported` is the last state. There is no `paid`, `executed`, `settled` or `failed` state, table, column, route, job,
  switch or role in the payout schema, and no code path calls a bank or payment-provider API. A test asserts all of it.
* The export is the **neutral CSV `export-1`**: no bank format is decided. It carries the batch id, the instruction id
  (`payout_reference`), the amount, the beneficiary id, the payout account id, the account last four digits and the
  account fingerprint. It carries **no account number, IFSC code, holder name or UPI id**, so it is not a bank
  instruction. Its first line says: NOT EXECUTED, NO PAYMENT HAS BEEN MADE.
* **One export per batch.** The first `POST .../export` builds the file inside the database, records it with its
  SHA-256 and the SHA-256 of the shadow manifest it was built from (a foreign key: the checksum chain), writes the
  `exported` event and returns the bytes. Every later `POST .../export` returns the *identical stored bytes* again and
  records a delivery row. Each call needs its own fresh step-up grant of the recorded owner account, even while
  step-up enforcement is `draft`. There is no GET that returns the bytes.
* Audit: the `exported` event, the export row, one `ledger_payout_export_deliveries` row per delivery (actor, grant,
  sha256, time; the delivery count and last delivery are derived from them) and a `payout_export_delivered` security
  log line.
* **W4 blocks and gate.** Approval, the manifest, the export and every re-delivery refuse, writing nothing and leaving
  the step-up grant unspent, with `payout_gate_closed` (`payment_payout_gate()` is closed for every provider, or for a
  provider a creator in the batch was paid through) or `payout_block` (`payout_blocks_in_force` reports any row for a
  creator in the batch). Both are read inside the action's transaction. W4's evidence writers do not take the payout
  lock, so a block committed while an action is running is not seen by that action. One blocked creator holds the whole
  batch, and a new walk includes that creator again: the walker does not yet exclude them. Rejection stays allowed.
* An exported batch keeps its instructions deducted from the creators' balances. There is **no abandon path**. If the
  file was never used, the owner voids it by hand after confirming that nothing was paid (an owner-run SQL
  statement, recorded in the owner's own log); until then the balance stays deducted.

## What the execution step needs (none of it exists, none of it is authorised)

1. **The owner's separate approval**, in writing, for a new migration and code that execute payouts.
2. **A settlement-import match** (ledger item 5, being designed): a bank or provider settlement file imported and
   matched to each `payout_reference` and amount, so that `paid` is something the ledger observes, never something an
   administrator or a job states.
3. **A decided bank format** and a place that decrypts account numbers. The database cannot (the application holds the
   key), so an executor needs a controlled, audited decrypt path of its own.
4. **The OD-5 clearance check** (`payment_payout_clearance_check`) called by every executor, and the same W4
   block and gate re-check at the moment of execution.
5. **L-FX-1** per-donation withholding and the Stripe payout-eligibility answers (G1, G2).

Until all of this exists the export is a record of what *would* be sent, nothing more.
