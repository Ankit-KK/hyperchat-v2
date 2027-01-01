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

## Payouts are closed until their safeguards are installed (migration 0123)

`payout_safeguards_missing()` names what creator payouts still need. While the list is not empty, or its answer is unknown,
the database refuses every new row (SQLSTATE `HC123`) in these tables, for rupee and foreign donations alike:

| Table | What cannot happen |
|---|---|
| `ledger_payout_approval_policy` | an approver is recorded; the same account records settlement files and bank receipts (0124, `docs/ledger-settlements.md`), so without an approver recorded before 0123 these wait as well |
| `ledger_payout_manifests` | a manifest is built |
| `ledger_payout_exports` | a first export |
| `ledger_payout_export_deliveries` | the same export file again |
| `payment_payout_clearances` | a payout clearance is issued |

* The routes answer 409 `safeguards_missing`. Nothing is written and the step-up grant stays unspent.
* The entries are `hold_history` (0145), `refund_dispute_reconciliation` (0146), `provider_evidence_resolution`,
  `provider_format_verified`, `funds_control` (0143) and `receipt_verification`. Only the migration that brings a safeguard
  takes out its entry. There is no setting, switch or table for it, and no runtime role can run or replace the function.
* **An empty list does not authorize a payout.** The owner's separate approval and everything on this page stay required.
* Agency payments have their own list and guard (docs/agency-program.md). Opening one side does not open the other.
* The upgrade to 0123 stops while a payout clearance is still valid (at most 7 days).
* The schema owner can change a trigger or a function; `app.payments.verify` reports it.
* A new function or route that reaches one of these tables fails `test_payout_safeguards_db.py` or
  `test_payout_safeguards_units.py` until it is listed there.

## Payouts wait for the confirmation of this database (migration 0150)

The recorded owner confirms once per database, with a passkey, that the reserves, adjustments, exports and voided lines of
exported batches in it are complete
(`POST /api/v1/admin/payouts/restore-confirmation`). A restored database is another one, so it needs its own confirmation,
and so does the first one after the installation. Until then the database refuses (SQLSTATE `HC125`) a new
batch, every event of a batch (also a rejection and an expiry), a void, a manifest, an export, a re-delivery and a payout
clearance; the routes answer 409 `restore_unconfirmed`, nothing is written and the step-up grant stays unspent. The walk
calculates nothing either: it expires and voids nothing, every creator and the close answer `restore_unconfirmed`, and the
exit code is 2. After the confirmation run the same `--as-of` again. The steps are in
[backup-recovery.md](backup-recovery.md), "Payout confirmation after a restore". A confirmation authorizes no payout: every
gate below stays.

## Creator reserves and adjustments (migration 0150)

Only the recorded owner records one, with a passkey on every stored value. Nothing is recorded by the installation.

* **A percentage** (`kind: rate`) holds that part of every donation that arrives after the step, on top of the provider's
  reserve and never more than the donation. When it is lowered or released, the lower rate counts for the donations held so
  far as well; when it is raised, only for later donations. The provider's part and the creator's part are stored apart, and
  together they never hold more of a donation than what is not paid out of it.
* **A fixed amount** (`kind: amount`) holds money that had arrived when the step was recorded, the newest first. Money that
  arrives later is never used to fill it. A refund, a lost dispute or a deduction uses up the held money first, so the reserve
  can become smaller than its amount; the list says when and why (`amount_explained`), and the owner may raise it. A donation
  or a deduction from before the step that counts again may fill it again. `reserve-preview` shows the effect of an amount first.
* A review date is mandatory. Nothing ends by itself; an overdue review is shown.
* **An open batch** whose creator got another step since the build is refused (`reserve_changed`), also when the old value
  was put back: reject it and walk again. A creator whose reserve changes between the build of an instruction and the close
  gets an excluded line, and the amount stays owed.
* **An exported batch stays as it is.** The answer and the list name it (`exported_batches`), so that the owner sees it.
* **Adjustments.** The same request again answers `already_recorded` and writes nothing. A further adjustment on the same
  evidence must name the newest one with it. A write-off is at most what the creator owes, a fee waiver at most the
  platform's share. A credit that takes a deduction back names it (`undoes`); all credits naming one deduction are together
  at most that deduction, less what was written off of it. A write-off is refused while the calculation waits or stops.

### One payout at a time, and what each one stores

A creator's next payout is calculated when the earlier one was exported, rejected or expired; until then the answer is
`earlier_payout_open`. Each payout stores per donation, deduction and credit what it settles and what it holds back
(`ledger_payout_instruction_shares`), so every result can be calculated again. The installation is refused while a payout
from before it counts, and says how many. One that is not voided: reject or expire its batch with the installed version
first. An exported one counts for good, also after a void, so 0150 cannot be installed while one exists.

### Debts that stand again

A creator can owe money (a refund after the payout, a deduction). Later donations pay it. When such a donation is rejected
afterwards, the debt stands again. The balance says how much is owed; `ledger_reinstatement_notes` says why.

* A note names the debt, the rejected donation, the event that caused it and the amount. It is never changed, moves no money
  and is no booking. **Never add the notes up as a debt**: `owed_now_inr_paise` comes from the balance.
* Only an event that changes a donation between rejected and not rejected causes notes, and each event is handled once. A
  later approval takes the note back with a note of its own. A booking or a decision that becomes visible late, with an
  earlier time, is an event too: the difference is written with it.
* The notes are written with the calculation, in one transaction. They are listed at
  `GET /api/v1/admin/ledger/creators/{id}/reinstatements`.
* The calculation stops the creator, with an alert, when what is owed has no recorded cause (`debt_not_explained`), when the
  notes and the facts differ (`records_differ`), when more was written off than was lost (`written_off_too_much`: for example
  the donation is approved again after the write-off), or when a line of an exported payout was voided
  (`exported_payout_voided`). The first three end when the cause is gone. There is no switch that ends one.

### A write-off that was too high

`written_off_too_much` also ends when the recorded owner decides on the write-off, with a passkey, a reason and evidence.
`GET /api/v1/admin/ledger/creators/{id}/adjustments` lists each one with what is too much by today's facts, what was decided
and what is still open. Both ways use `POST /api/v1/admin/ledger/creators/{id}/adjustments` and name the write-off (`resolves`):

* **Deduct it again**, the usual way: an amount below 0. It is a real deduction. A later refund can leave the creator owing it.
* **Leave it with the creator**: `kind: write_off_left` and the exact amount. It changes no balance; `left_with_creator` in the
  list only says how much was left of which write-off, and why. Never add it up as money. It has a condition of its own: "Required before
  money is left with a creator", below.

Every adjustment needs evidence. For a decision on a write-off a short note by the owner is enough as the file.

Both may be combined, together never above what is still open; the amount is calculated again under the locks of the payout
calculation. With several write-offs the oldest comes first, because a deduction there changes what is too much in the later
ones. If more turns out to be too much later, the creator stops again for the difference; the same amount stays decided. A
rejection of the late donation ends the stop by itself, a refund does not. Neither way ends another stop, hold or reserve, and
both are refused while the calculation waits or stops for another reason.

**More decided than is too much.** After a decision the late donation can be rejected, or a refund from before the write-off
can be booked late. Then the write-off was right after all, but the deduction still counts, so the creator owes that amount
again. The list shows both amounts and the difference (`decided_above_inr_paise`), and so does the page before the
confirmation after a restore. Repair it with a credit that names the deduction (`undoes`), at most for the difference. An
amount that was left needs no repair: it moved no money. If the donation is approved again after the credit, the write-off is
open again.

## Every gate a payout passes, with its test

Withholding one unsettled foreign donation (0122) opens none of these. Each still refuses on its own.

| Gate (codes) | Where | Test |
|---|---|---|
| **A safeguard is not installed** (`safeguards_missing`, 0123) | approver, manifest, export, re-delivery, clearance | `test_payout_safeguards_db.py` |
| **Payout records of this database not confirmed** (`restore_unconfirmed`, 0150) | payout build, write-off, expiry, close, approval, reject, manifest, export, re-delivery, clearance | `test_creator_reserves_db.py`, `test_creator_debt_records_db.py` |
| **The creator's reserve changed since the build** (`reserve_changed`, 0150) | close, every later stage | same file |
| **An earlier payout is open** (`earlier_payout_open`, 0150) | payout build, write-off | `test_creator_debt_records_db.py` |
| **What is owed is not explained** (`debt_not_explained`, `records_differ`, `written_off_too_much`, 0150) | payout build, write-off | same file; the decision on a write-off: `test_write_off_decisions_db.py` |
| **A line of an exported payout was voided** (`exported_payout_voided` for the creator, `instruction_voided` for the batch, 0150) | payout build, write-off; every later stage of the batch | same file |
| **Paying the batch would make a fixed reserve smaller** (`reserve_smaller`, 0150) | approval and every later stage | same file |
| Accounting not active (`accounting_not_active`) | payout build | `test_ledger_payout_db.py`: `test_a_block_keeps_its_evidence_and_alerts_critically_once_a_day` |
| Creator not active (`creator_not_active`) | payout build | same file: `test_a_suspended_creator_blocks` |
| KYC hold (`kyc_payout_hold`) | payout build | same file: `test_a_kyc_hold_blocks_until_it_is_cleared` |
| A reversal the ledger has not posted (`ledger_behind`) | payout build | same file: `test_an_unmirrored_reversal_blocks` |
| Fee above 11 % (`fee_above_ceiling`) | payout build | same file: `test_a_fee_above_the_ceiling_blocks` |
| Evaluation error (`evaluation_failed`) | payout build | same file: `test_an_evaluation_error_commits_the_blocked_evidence_and_the_alert` |
| Negative balance above the threshold (`manual_review`) | payout build | same file: `test_the_review_threshold_is_strictly_above_inr_5000_and_never_caps_the_balance` |
| Not payable, hold-back, reserve | payout figures | same file: `test_rules_are_data_holdback_reserve_and_not_payable` |
| PAY-15 hold on one donation | payout figures | same file: `test_a_pay15_hold_withholds_only_that_donation_until_it_clears` |
| **Not approved: pending or rejected** (0123) | payout figures | `test_ledger_held_funds_db.py`: `test_only_an_approved_donation_is_payable`, `test_a_payout_pays_the_eligible_donations_of_a_creator_only`, `test_an_approval_alone_releases_nothing_else` |
| **Rejected between the build and the export** (`balance_changed`, 0123) | every later stage | same file: `test_a_rejection_before_the_export_counts_as_unpaid_and_after_it_moves_nothing`, `test_no_payout_stage_passes_after_a_rejection` |
| **A donation in the batch is no longer payable, whatever else was earned; or what an instruction included is not recorded** (`balance_changed`, 0123) | every later stage | same file: `test_other_earnings_never_cover_a_rejected_donation`, `test_one_rejected_donation_of_several_refuses_the_batch`, `test_a_dispute_a_hold_and_a_refund_that_other_earnings_cover`, `test_a_batch_without_a_record_of_its_donations_is_refused`, `test_a_rejection_and_an_export_exclude_each_other` |
| **Approved again, money still in the held account** (0123) | payout figures | same file: `test_a_rejection_moves_both_shares_and_an_approval_moves_them_back_once_per_change` |
| **Shares not final: that donation only** (0122) | payout figures | `test_ledger_fx_shares_db.py`: `test_only_the_unsettled_donation_is_withheld_and_a_later_difference_goes_to_the_next_payout`, `test_one_creator_with_settled_unsettled_and_disputed_donations`, `test_an_inr_donation_through_stripe_waits_for_settlement_evidence_as_a_foreign_one_does` |
| **Evidence disagrees, is in two settlements, withdrawn or unresolved after a contradiction, or the booked split is wrong: whole account** (`fx_unreconciled`, 0122) | blocks: batch close and every later stage | same file: `test_changed_evidence_holds_the_whole_account_at_once_with_no_walker_and_releases_it`, `test_two_settled_lines_that_disagree_before_any_record_hold_the_account`, `test_booked_shares_that_are_not_the_approved_split_hold_the_account`, `test_ledger_fx_evidence_db.py` (status, hold, total, changed line, file-only line, bank receipt), `test_the_account_hold_stays_while_another_donation_of_the_creator_is_released`, `test_every_payout_stage_refuses_while_a_foreign_donation_is_not_reconciled`; `test_ledger_fx_rules_db.py`: `test_rules_10_and_11_...`, `test_rule_10_...`; `test_ledger_fx_receipt_verified_db.py`: `test_under_0122_alone_a_hold_that_began_does_not_end` |
| Disputes, refunds in progress, evaluation, mismatches (`inquiry_open`, `chargeback_open`, `chargeback_appeal`, `refund_pending`, `evaluation_pending`, `accounting_hold`, `reconciliation_mismatch`, `reconciler_unmatched`) | blocks | `test_reversals_b_db.py`: `test_blocks_follow_...`, `test_a_dispute_that_goes_to_arbitration_still_blocks_as_an_appeal`; `test_stripe_reversals_db.py`; `test_w8_stripe_monitor_db.py` |
| **A Razorpay dispute is `closed` and nobody confirmed what it meant** (`dispute_outcome_unconfirmed`), **or the confirmation is not stored outside this server yet** (`dispute_outcome_unsecured`): that donation (migration 9159, a placeholder number) | blocks | `test_second_person_db.py`: `test_a_closed_dispute_blocks_the_donation`, `test_lost_is_deducted_at_once_and_blocked_until_the_record_is_outside`, `test_won_counts_only_after_the_record_is_outside` |
| Provider gate closed (`accounting_not_active`, `account_mismatch`, `evaluation_backlog`, `evaluation_pending`, `integrity_mismatch`, `monitor_stale`, `reconciler_gap`) | blocks, walk, close | `test_reversals_b_db.py`, `test_w8_stripe_monitor_db.py`; `test_payout_fence_db.py`: C1, C2 |
| A block or closed gate at approval, manifest, export and re-delivery (`payout_block`, `payout_gate_closed`, `blocks_present`) | every later stage | `test_payout_batches_db.py`: `test_a_closed_gate_or_a_w4_block_refuses_every_step_and_writes_nothing`, `test_a_w4_block_refuses_approval_manifest_and_first_export` |
| Payout account (`account_missing`, `account_unverified`, `account_changed`) | close, later stages | same file: `test_close_excludes_a_creator_without_a_verified_account_and_keeps_the_amount_owed`, `test_rejection_voids_the_batch_and_a_changed_account_refuses_approval` |
| The creator is owed less than the batch pays (`balance_changed`) | later stages | same file: `test_a_refund_after_the_build_refuses_approval` |
| Nothing payable in the batch (`nothing_to_pay`) | approval | same file: `test_a_batch_whose_every_line_is_excluded_has_nothing_to_pay` |
| Order and window (`not_open`, `not_approved`, `not_manifested`, `expired`, `not_after_latest`) | every stage | same file: `test_the_export_needs_a_manifest_and_the_recorded_owner`, `test_an_open_batch_older_than_its_window_expires_and_voids_its_instructions`, `test_close_excludes_...` |
| Recorded owner, step-up, exact batch (`owner_unset`, `owner_inactive`, `not_owner`, `step_up_required`, `digest_mismatch`) | approval, reject, manifest, export | same file: `test_only_the_recorded_owner_approves_and_the_manifest_is_recorded`, `test_an_inactive_owner_account_approves_nothing`, `test_the_definers_refuse_without_a_grant_whatever_the_caller` |
| Stored export bytes changed (`data_corrupted`) | re-delivery | no test: the table's own hash CHECK refuses such a row first, so the second check cannot be reached |
| Nothing changes during a payout decision | the fence | `test_payout_fence_db.py`: T1 to T9 |
| Nothing can pay | the whole path | `test_payout_batches_db.py`: `test_nothing_in_the_payout_path_can_pay_or_execute` |

## Reconciliation check before a payout (owner 2026-12-23)

The recorded owner does this check before approving a batch and keeps the result with the batch's records. It is done by
hand. The system's own holds above stay in force whatever it finds.

1. **Run the ledger check** (`app.ledger.check`). A violation, or anything under `behind`, stops the batch.
2. **Refund principal.** For every creator in the batch, compare the provider's list of refunds with the refunds recorded in
   HyperChat and the reversals in the ledger: the same refund ids, the same amounts.
3. **Creator payable amount.** Compare each line of the batch with the ledger's payout figures of that creator.
4. **Refunds with an unknown exchange cost** (`refund_cost_missing`). Note them. The cost is HyperChat's, so it alone stops no
   creator's payout. It is never estimated and never entered as zero.
5. **If step 2 or 3 cannot be established reliably for a creator, that creator is not paid.** A line cannot be taken out of a
   batch, so reject the whole batch and find the cause first.

Record: batch id, date, who checked, the result of each step, and the refunds listed under 4. How long a refund cost may stay
unknown is not decided.

## Required before any payout: 0145 and 0146

The owner requires migrations 0145 and 0146 before any real payout or executable payout export, for rupee and foreign
donations, and before the verification of bank receipts is activated (2026-12-24).

- **0145** adds a recorded history of the settlement hold.
- **0146** adds the reconciliation of settlement refund lines.

## Required before money is left with a creator: the accountant's confirmation

Before `write_off_left` (0150) is used with real money, the accountant has confirmed how such an amount is classified (owner
2026-12-26). The database does not check this. The deduction does not depend on it.

## Concurrency: the payout fence (L2, owner 12-13)

A block is not written by anyone: it is derived from source facts, such as evidence, PAY-15 state, monitor runs,
reconciler findings and ledger rows. So the fence is on the sources.

* **Writers.** Every source table carries the statement trigger `<table>_payout_fence`:
  * The tables are 0097's `FENCED` and, since 0122, the settlement batches, settlements, lines, their states, matches,
    discrepancies, bank receipts, FX records and final shares, and since 0123 the
    batch lines and events and what each instruction included, and since 0150
    the reserve steps, the shares per payout and `payment_recovery_events` (when a donation arrived). They are every
    base table read by `payment_payout_block_rows`,
    `payment_payout_gate`, `payout_blocks_in_force`, `payment_stripe_coverage`, `payment_razorpay_coverage` (0157)
    and `ledger_payout_figures`.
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
  (migration 0140). No holder of `pyba` waits for a passkey or a session. After it they take only these locks:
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
5. **L-FX-1** per-donation withholding (in the figures since 0122) and the Stripe payout-eligibility answers (G1, G2).

Until all of this exists the export is a record of what *would* be sent, nothing more.
