# Payout export and the execution gate

**Status: export only. Payout execution does not exist in HyperChat V2 and must stay impossible until the owner
separately approves it.** This page records what the export (migration 0097) does, what it
deliberately does not do, and what the later execution step needs before anyone may build it.

## What exists

A batch moves through these states (all in `ledger_payout_batch_events`):

```
walk -> open --approve (recorded owner)--> approved --manifest (shadow)--> manifested --export (recorded owner)--> exported
open | approved | manifested --reject (recorded owner)--> rejected
open | approved | manifested --window (3 days max)--> expired
```

* **Reject is owner-only (owner decision 12-13).** Only the recorded owner account may reject a batch, whether it is
  open, approved or manifested. The reject needs a passkey step-up for `payout.batch.reject` and a reason of 10 to
  500 characters. It writes an audit row in `ledger_payout_batch_events` with the actor, the grant and the reason,
  and voids the batch's instructions.
  * The rule is enforced in the definer `ledger_payout_batch_reject`, on the claimed grant's user, so no route or
    direct caller can avoid it.
  * Another administrator, even with a valid grant, gets `not_owner` (`403`). With no owner recorded, the reject
    refuses `owner_unset` before it claims the grant.
  * A refusal writes nothing, and the grant stays unspent.
  * **The owner must be configured before production payout activation (owner decision 12-14).** Until the schema
    owner records the approver in `ledger_payout_approval_policy`, every owner-only step fails closed with
    `owner_unset`: approve, reject and export. Nobody can reject a batch then, so an unexported batch can only expire
    at the end of its window. This stays as it is: there is no fallback approver and no code path around it.
* **An exported batch is immutable until A3 (owner decision 12-13).** Once a batch is exported, nothing can change
  it: no withdrawal, expiry, cancellation, replacement or time-based retry.
  * `exported` is a terminal event, so a reject answers `not_open`.
  * The expiry sweep never selects an exported batch, however old it is.
  * A re-delivery returns the identical stored bytes, and it is not a retry.
  * Tests assert that a reject and an expiry both refuse an exported batch.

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
* **W4 blocks and gate, at all four points (LB-0090, owner 12-13).** Blocks come from 0084
  (`payout_blocks_in_force`, `payment_payout_gate()`), and every check below uses the same predicate at `now()`.
  * **Construction** (`ledger_payout_batch_close`). If no provider's gate is open, the build refuses
    `payout_gate_closed` and writes nothing. The walker checks the gate first, before anything else, so a refused walk
    writes nothing either. Otherwise a creator with any block in force gets an **excluded** line, `payout_gate_closed`
    when that creator's provider gate is closed and `payout_block` otherwise. Its instruction is voided at once, as for
    `account_missing`, so the amount stays owed, is never treated as paid, and the next walk evaluates it again.
  * **Approval, manifest, export and every re-delivery** refuse the whole batch with `payout_gate_closed` or
    `payout_block` if a block appears after the build. They write nothing and leave the step-up grant unspent.
  * A blocked creator therefore never reaches a manifest or an export. Lines and manifests are never edited. A batch
    held by a later block is rejected by the owner (allowed until it is exported), which voids its instructions. The
    next walk builds a **new** batch that excludes the blocked creator, and the owner approves that batch afresh.

## Concurrency: the payout fence (L2, owner 12-13)

A block is not written by anyone: it is derived from source facts, such as evidence, PAY-15 state, monitor runs,
reconciler findings and ledger rows. So the fence is on the sources.

* **Writers.** Every source table carries the statement trigger `<table>_payout_fence`:
  * The tables are 0097's `FENCED`. They are every base table read by `payment_payout_block_rows`,
    `payment_payout_gate`, `payout_blocks_in_force`, `payment_stripe_coverage` and `ledger_payout_figures`.
  * Each statement that writes one takes `pg_advisory_xact_lock_shared(1887003233, 0)` (key 'pyba') until commit,
    whoever writes: a definer, app SQL, the ETL or psql.
  * Shared holders never wait for each other.
  * A test derives the same table set from the catalog (T4), so a new source without the fence fails CI.
  * **Every writer participates (owner decision 12-13).** A test lists every function and trigger in the catalog
    that inserts into, updates, deletes from or truncates a table those predicates read. It asserts that each of
    them writes only fenced tables, that no function switches triggers off, and that no runtime role may set
    `session_replication_role`. A writer added later without the shared lock therefore fails CI.
* **Payout actions.** The six actions are walk prepare, close, approve, reject, manifest and export/re-delivery. Each
  calls `ledger_payout_lock()` as its first statement, which:
  * refuses unless the transaction is READ COMMITTED (a REPEATABLE READ snapshot predates the lock);
  * bounds `lock_timeout` to at most 5 s;
  * takes the same key EXCLUSIVE;
  * refuses when the transaction is older than 30 s, because the gate's freshness clocks read `now()`.

  A refusal raises `lock_not_available`, so nothing is written. The API answers `503 busy`, and the grant is not spent.

  The 5 s bound applies to every lock wait in the rest of the action, not only to the first one (owner decision
  12-13, fail closed). A timeout at any point rolls back the whole action, with no partial state, no event, no
  instruction or void change, and the grant left unspent. Tests time out a reject after it has claimed its grant,
  and a build after it has started writing.
* **Guarantee.** A source write committed before the action took the lock is seen by the action's re-check, which runs
  in a later statement. A writer holding the shared lock makes the action wait, then the action sees the write. A
  writer arriving while the action holds the lock, or is queued for it, waits until the action commits. Its block is
  then caught by every later stage. No source fact commits inside an action's decision window.

### Lock order

* **Writers:** `pyba` SHARED is taken at their first source write. This may come after locks they already hold: a
  donation row lock, `hyperchat:efw:*`, `hyperchat:capture-unfinalized:*`, `hyperchat:payment-recovery`,
  `hyperchat:reversal-monitor` (0084), `ledg`, or `payment_accounting_state` FOR UPDATE. Their existing mutual order is
  unchanged.
* **Payout actions:** `pyba` EXCLUSIVE is outermost: the first lock after those of `stepup_consume`: the request's
  own grant row, then, shared and until the commit, the approving administrator's account, passkey and session
  (migration 0139; `9029` until its turn). No holder of `pyba` waits for a passkey or a session. After it they take only these locks:
  * rows of the payout-private tables (batches, lines, events, manifests, voids, exports, deliveries);
  * their own step-up grant (`stepup_authorize`);
  * the FOR KEY SHARE that the foreign keys of new lines and voids take on `streamers` and
    `ledger_payout_instructions`.

  Every read of a block, gate, figure or account is a plain SELECT. T7 checks this statically.

### Deadlock analysis

* **D1, the payout side.** Under the exclusive lock, an action never waits for a lock that a source writer holds, with
  one exception covered by D3. Reads never wait on row locks. The payout-private rows and the request's own grant are
  never locked by a source writer.
* **D2, the writer side.** No source writer locks a payout-private row.
* **D3, foreign keys.**
  * Lines and voids take KEY SHARE on `streamers` and `ledger_payout_instructions` rows.
  * KEY SHARE conflicts only with FOR UPDATE, DELETE or a key change. FOR NO KEY UPDATE and ordinary UPDATEs do not
    conflict with it.
  * The FOR UPDATE row locks on `streamers` in the code are in profile, settings, name, owner and image writes. None of
    those transactions writes a fenced table.
  * Nothing locks instruction rows FOR UPDATE.
  * Deleting a creator who is in a batch being built could form a cycle. PostgreSQL's deadlock detector would abort one
    side (40P01), and nothing would be written or half-written. The creator delete fails on the RESTRICT foreign keys
    anyway.
* **D4, queueing.**
  * A new shared request queues behind a waiting exclusive one, so actions are not starved.
  * This could form a soft cycle: writer A holds the shared lock and waits for a row that writer B holds, while B
    queues for the shared lock behind the waiting action.
  * PostgreSQL's deadlock detector resolves this by reordering the wait queue: B is granted ahead of the action.
    Nobody is aborted; the delay is at most `deadlock_timeout`.
  * T8 exercises the webhook shape and asserts zero 40P01.
* **The lock mode never changes direction.** Writers never take `pyba` exclusive, and actions never take it shared
  first and then upgrade. T7 asserts that only `ledger_payout_lock` and `payout_source_fence` mention the key.
* **Liveness.**
  * An action waits at most 5 s and then refuses `busy`.
  * A writer waits at most one payout action's transaction. That is milliseconds, because there is no network call
    inside: the CSV is built in SQL.
  * While an action is queued, new source writes wait behind it for at most the same 5 s.

* **Re-checked after merging 0091-0096 (main 40e5201f).** The new code adds no payout-lock interaction. 0094's
  settlement import writes only its own tables, none of them fenced, under its own `setl` lock, which payout
  actions never take, and a test asserts that no payout function reads those tables. 0096's gated walker writes
  `ledger_entries` as 0083's walker does, so it is an ordinary shared-lock writer (D2). The only new row locks are
  on `legal_document_kinds` (0091) and `stepup_enforcement` (0095), and no payout action touches either.

### Not built

The post-export `withdraw_requested` / `withdrawn` states are not built (owner decision 12-13: an exported batch is
immutable until A3).

* An exported batch keeps its instructions deducted from the creators' balances until A3 (the result import). There
  is **no abandon path, manual void or cancellation**: no route, function or documented owner SQL changes an exported
  batch before A3 decides what happened to it.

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
