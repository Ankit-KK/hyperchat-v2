# Ledger settlement records (migration 0094, ledger item 5)

**Shadow evidence only. Nothing here moves money, posts to the ledger, changes a payout rule, instruction or figure, or
calls a gateway. No payout function reads these tables: a settlement, a bank receipt or a reconciliation never authorizes a
creator or agency payout** (only 0075's `ledger_payout_rules` decide eligibility, and a test asserts nothing outside the
settlement family reads these tables; a later payout change may add a *block* on them, never an authorization).

A settlement record is a gateway's own report of what it paid out and for which payments. This PR (PR 1) holds the evidence
model, the **file import** (the historical, independent-check and recovery path) and the **owner's entry of bank
receipts**. The API sync workers for Razorpay and Stripe are later PRs on the same tables (`SETTLEMENT-RECORDS-DESIGN`
r2). Provider-reported facts and the bank receipt are **separate records, never merged**.

## What is recorded
| Table | One row per | Notes |
|---|---|---|
| `ledger_settlement_batches` | evidence batch | today a **file**: provider, label, **SHA-256 (unique)**, size, format, amount unit, mapping `provisional`, row count, period, who, the step-up grant. **The raw file is not stored.** The API PRs add `source` values. |
| `ledger_settlements` | provider settlement / payout | Razorpay `setl_...`, Stripe `po_...` |
| `ledger_settlement_states` | observed settlement facts | **mutable facts, appended, newest governs**: status, UTR |
| `ledger_settlement_lines` | transaction | **immutable money facts only**: kind, payment id, currency, gross, fee, tax, net (= gross - fee - tax), FX facts. A line that disagrees with the stored one is a conflict and refuses the whole batch. |
| `ledger_settlement_line_states` | observed line facts | settled, on hold, provider status, available on, settled at; appended, newest governs |
| `ledger_settlement_matches` | match of a line to the ledger | append-only; the newest row per line governs |
| `ledger_settlement_receipts` | **bank receipt** | provider, stage, the settlement it claims to cover, bank reference, amount, value date, last four of the account, how it arrived (the owner's passkey; `owner_entry` before 0124), who and which grant. A correction supersedes a row; amount 0 withdraws one. |
| `ledger_settlement_documents` | document of a receipt or a transfer | kind, SHA-256 and file name, never the content (0124) |
| `ledger_settlement_transfers` and its parts | international transfer | closed, see below (0124) |
| `ledger_settlement_reconciliations` | settlement and stage, or receipt | the sum of the stored lines against the receipts of a stage (newest governs) |
| `ledger_settlement_policy` | the one owner-set row | `receipt_grace_days` (default 3) |

All are owner-owned; all but the policy row are append-only for every role, the owner too (0067's
`ledger_entries_append_only`). The only runtime access is `hyperchat_readonly` SELECT and, through five definers (nine since 0124),
`hyperchat_app`. No new database role in this PR. The REVOKEs and the migration's self-check cover every LOGIN runtime
role (0088's list, `hyperchat_ledger_poster` included) and PUBLIC. All fourteen functions run with
`search_path = pg_catalog, pg_temp` and name every object by its schema.

## How a line is matched
By `(provider, provider_payment_id)` against the ledger's `gross_recognized` entry (Razorpay `pay_...`, Stripe the
PaymentIntent `pi_...`). A payment line is compared **only when the provider says it is settled** (Razorpay: settled and not
on hold) **or available** (Stripe); anything else, **including unknown** (since 0122 an unknown hold too), is `pending` and
nothing is compared. **A rupee donation through Razorpay is classed as it was before 0122** (owner 2026-12-23): an unknown
hold counts as no hold, and the confirmation below is not asked. Its INR is final when it is paid, and no payout or ledger
figure reads its class.

**Who may read** (0122, owner 2026-12-23). The import preview, like the administrators' ledger summary and entry list, asks
`admin_session_present(actor)`: this active administrator has a session that is live at that moment. The reads are STABLE and
the check is VOLATILE on purpose, so a statement or a cursor that began earlier is not answered from before the session
ended. The function is for reads only and holds nothing; a write needs the check that a later migration (0135) adds. No runtime role
may run it. This change does not claim complete protection against concurrent changes; the documented limits are in the
internal design record.

**The settlement of a foreign donation, and of every donation through Stripe, must be confirmed too** (0122, owner Q-115: "If settlement evidence is missing, incomplete or inconsistent,
the affected donation remains unsettled."). `ledger_settlement_confirmed(settlement)` is true only when:
- the provider's newest status for it is `processed` (Razorpay) or `paid` (Stripe);
- the sync's newest stored read of it covers every stored line. **An imported file alone confirms nothing**, and a line only
  a file names stops its whole settlement from counting;
- no stored discrepancy contradicts the lines: `total_mismatch` at their current sum, `currency_mismatch`, `line_conflict`.

Every line of such a donation in any other settlement is `pending`, in the import, the preview and the rematch. Good to know:
- A reported contradiction stays until the lines change. If the provider later agrees with unchanged lines, or after a
  `line_conflict`, the settlement stays blocked.
- A line a file added first stays unconfirmed even when the provider later reports the same line, unless that read also
  changes something else: a read that changes nothing is not stored (0099's `already_applied`).
- The readers that decide money (0098, 0122) ask the rule at every read, not the stored class.

| Class | Meaning |
|---|---|
| `exact` | settled INR equals the ledger's gross INR (for a Stripe non-INR donation, its 0083 provisional amount) |
| `fx_difference` | not equal, and the donation was in a foreign currency: the L-FX-1 class a human explains |
| `unexplained` | not equal on an INR donation |
| `needs_fx_evidence` | the line is not in INR, so its INR value is unknown (G4); never guessed, still blocking |
| `pending` | the provider has not settled / made it available (or says nothing) |
| `unmatched` | no posted donation has that payment id yet; `ledger_settlement_rematch` fixes it after the poster catches up |
| `not_compared` | fee, transfer, payout, adjustment; refunds and disputes are linked to their donation, not compared per line |

`ledger_settlement_status(streamer, as_of)` (owner-only) counts a creator's payment lines by class, the donations with no
settlement line at all, and the donations still in `ledger_fx_unsettled` with no `exact`/`fx_difference` evidence.

**Evidence is not an adjustment.** The settlement FX adjustment (`fx_settlement_adjustment`, signed INR) is ledger item 6;
its `source_version` will be the positive `ledger_settlements.id` (0083's CHECK and 0067's unique key already expect that).
Until it is posted, a Stripe donation stays in `ledger_fx_unsettled`. The payout of any foreign donation, and of any Stripe donation, stays blocked until
its shares are final (0122, `docs/payments-api.md`).

## The bank receipt and the reconciliation
A receipt is recorded **by the recorded owner account only, with its passkey** (0124, Q-11):
`POST .../receipts`. Any administrator reads the receipts and reconciliations (`GET .../receipts`, `GET
.../reconciliations`, `GET .../batches`).

- **Who:** the account named by the newest row of `ledger_payout_approval_policy` (0090), which must be an active
  administrator. Without such a row the answer is `owner_unset`: that is how V2 ships. Another administrator's passkey is
  refused (`not_owner`) and stays unspent. The same holds for a file import. The database accepts a new row only once every
  payout safeguard is installed (0123, `docs/payout-execution-gate.md`); a row recorded before 0123 still counts. Without
  any row no file or receipt is recorded. The file preview and the API sync do not need the row.
- **The session:** the passkey's own session must be live, by the clock, when the record is written; another session of the
  owner is no substitute (`not_authorized`, 403). It stays locked until the transaction ends, so a sign-out either comes
  first and stops the record, or waits for it. REPEATABLE READ and SERIALIZABLE are refused.
- **What the passkey names:** every value that is stored, and one SHA-256 over the documents (their kinds, hashes and
  names, in any order). Step-up `ledger.settlement.receipt`, required in `draft` too.
- **Documents:** `kind` (`bank_receipt`, `fira`, `partner_statement`, `other`), SHA-256 and file name, up to 20. A new
  amount needs at least one and its bank reference. **The documents themselves are not stored here**, so real use waits
  for the private evidence storage.
- **Missing stays missing:** an unknown settlement, note or account number is sent as null, never as zero or a guess.
- **Corrections:** a new receipt with `supersedes`; amount 0 withdraws the old one, but proves nothing: until a verified
  receipt replaces the entry, no settlement that ever had this receipt settles a foreign donation or ends an evidence hold
  (0122). A correction may name another settlement: both are reconciled again, every settlement the corrected receipts ever
  named is evaluated again, and a donation whose evidence hold it causes is alerted in the same step. Nothing stored is
  changed or deleted.
- **Reference:** unique whatever its case among the receipts that still count, once for the Indian bank side and once for
  the US partner's bank.
- **In the database:** a trigger refuses a file batch, a receipt or a document written without the owner's grant of the
  same transaction, from the database owner too. API sync batches are not affected. Receipts entered before this
  migration keep `source = 'owner_entry'` and have no passkey.
- Refusals: `bad_request`, `owner_unset`, `owner_inactive`, `not_owner`, `step_up_required`, `duplicate_reference`,
  `already_superseded`, `not_found`, `arrangement_not_approved`. None spends a grant.

## The record of an international transfer: closed
0124 has the tables and functions for a transfer from the US partner to India, and the **database refuses every one** until
gate P-14 (Q-113, Q-114, Q-116). `ledger_settlement_transfers` has `CHECK (false)`
(`ledger_settlement_transfers_arrangement_check`), and every part needs a transfer row. It holds for every role, the recorded
owner with a passkey and the database owner included. There is no switch: only a later migration can open it. 0094's CHECK on
Stripe `hyperchat_control` receipts is unchanged.

- **Tables:** `transfers` (source currency and amount sent, INR received, rate as typed, bank reference, dates),
  `transfer_payouts` (how much of each payout is covered: several transfers per payout and several payouts per transfer fit),
  `transfer_deductions` (each with its own document), `transfer_retentions` (what the partner kept) and
  `retention_classes`. Kept money is **unclassified, never a cost by default**; nothing can write a classification yet.
- **Unknown stays empty.** Every value is named in a request, an unknown one is null. No rate, fee, currency or amount is
  calculated or filled in.
- **Two sums, never converted into each other.** Source currency: covered = sent + deductions + kept, exactly. INR, only when
  the rate and the INR received are both known: INR received + INR deductions against sent x rate. The allowed difference is
  half of the last typed decimal of the rate on the amount sent, plus half a paisa: 5,000.5 paise for USD 10,000.00 at
  `83.12`, 50.5 at `83.1234`. A larger one is `unexplained_difference`, never booked as FX or a fee.
- **A payout is final** when the sync read it as `paid` and every line is available. A payout known only from a file has no
  status, so it is not final. A currency without a known minor unit (`agency_currency_precision`) is refused.
- **Refusals, in this order:** `bad_request`, `owner_unset`, `owner_inactive`, `bad_currency`, `payout_not_final`,
  `not_found`, `already_superseded`, `over_allocated`, `unexplained_difference`, `duplicate_reference`,
  `already_used_for_settlement`, `partial_transfer_rules_not_approved`, `combined_transfer_rules_not_approved`,
  `deduction_rules_not_approved`, `retention_rules_not_approved`, `arrangement_not_approved`. All come before a passkey is
  asked for; `?dry_run=true` gives the same answers.
- **Corrections** are a new linked record. One that replaces a transfer whose payout has a donation with a final settlement
  record is refused; a reversal mechanism is later work (P-14).
- **No effect on payouts:** no payout, FX, commission or reconciliation function reads these tables, and recording calls none.

## Stages

**A recorded receipt is not a verified one** (0122, owner 2026-12-23). `ledger_settlement_receipt_verified(receipt)` answers **no**
for every receipt, and no table, setting, role or administrator can change that. A foreign donation, or one through Stripe,
becomes final only when its settlement has a receipt, the receipts that count now are together exactly its net in its currency,
and every one of them is verified, so today none can. They are added up at every read; the stored
`matched` below is for review only. A later migration replaces that one function. It must bring what the owner requires: private stored evidence with its reference and fingerprint, a single-use
passkey approval of exactly those facts, refusal of missing or contradictory evidence, no silent replacement, and a permanent
record. The tables it reads must join 0097's payout fence. 0124 does not change that function: a receipt recorded with the
owner's passkey is recorded, not verified. Rupee donations through Razorpay do not depend on any of this.

Stages: Razorpay `bank_credit`; Stripe `partner_received` (settlement landing at the **US partner's** bank, a stated fact).
**A Stripe `hyperchat_control` receipt is refused as `arrangement_not_approved`** (and a CHECK on the table says the same):
no US-partner-to-HyperChat route is approved, and none is assumed. The later PR that adds the approved arrangements relaxes
the guard and the CHECK. Statement import comes later.

Each stage is reconciled on its own: the **sum of the stored lines** (`basis = line_sum`: only as complete as what was
imported; the API PRs add `reported_total`) against that stage's receipts: `matched`, `short`,
`over`, `no_receipt`, `late` (no receipt after the grace), `unexpected_receipt` (a receipt naming a settlement that does not
exist yet; `accounted` once it does; `withdrawn` if replaced), `unreconcilable` (more than one currency, or a receipt in
another one). **It is a status for review only.** The `late` alert and any payout effect are not part of this PR (the
worker PR raises the alert; nothing ever changes a payout).
- `GET .../receipts`, `GET .../reconciliations?provider=&open_only=` read them (open = not matched, accounted or withdrawn).

## Importing a file
`POST /api/v1/admin/ledger/settlements/import?provider=razorpay|stripe&amount_unit=minor|major&filename=...` with the raw
report as the request body (at most 10 MB and 10,000 lines, blank lines and the header not counted). Admin session, CSRF and Origin as every admin write.
- The **server** computes the SHA-256. Optional `expected_sha256`: a file whose hash is not the one its custody name gives
  is refused (`sha256_mismatch`) before anything else.
- `amount_unit` is never guessed: `minor` = integer subunits, `major` = decimals. It is recorded with the file.
- `dry_run=true`: parse, validate and classify, **write nothing (no batch row either)**, no grant needed.
- Without `dry_run`: step-up `ledger.settlement.import` on `settlement-file:{sha256}` with `{provider, rows, sha256, amount_unit}`
  (all strings), **required even while enforcement is draft**. Only the recorded owner account (above). The file
  is accepted **whole or not at all**: any bad row, unknown type or category, missing column, duplicate line, two UTRs for one
  settlement, or a line whose immutable facts disagree with the stored line refuses it, writes nothing and spends no grant.
  The same SHA-256 answers `already_imported` without spending a grant. An identical overlap with an earlier file adds no
  second line; a changed settled/available state is **appended**, never a conflict. **Exception (0124):** once the
  provider's API has read a settlement, no file changes the state of a line already stored in it, whether the API reported
  the same values, others or none. A file does not say when it was exported, so it counts as older; in particular it never
  lifts a hold. Only a later API read does. A line the file adds to such a settlement gets the state the file gives, once.
  The dry run follows the same rule.
- Errors name a row number and a column, never a cell value (the reports can hold donor-identifying fields).
- `GET .../batches` lists the stored SHA-256s (newest 1000) for the custody comparison below.

### More than 10,000 lines (0147)
The limit is checked for the check and the import, before either asks the database and before a passkey is spent
(`too_many_rows`). It is the uploaded file's own: the settlement sync reads at most 50,000 lines of one settlement, as the
database does.
- Export **by settlement date**, for a shorter period, so that each settlement is in one file.
- A settlement of more than 10,000 lines may come in several files, in any order, also overlapping: a line is stored once per
  settlement, and the result is the one of a single file. **Until all its files are stored its total is not complete, and
  HyperChat cannot tell that one is missing**: compare the number of lines with the provider's before you use the total.
  A recorded bank receipt can show it (`over` or `short`), but `matched` is no proof: missing lines can cancel each other out.
- The work grows with the lines the settlement already has, not only with those of the file.
- For a rupee settlement that only files have reported, import an older export before a newer one: the last file imported gives
  a line its state.
- A file stored before this limit and longer than it cannot be imported again after a restore, and a part of it has another
  SHA-256. `SELECT id, label, row_count FROM public.ledger_settlement_batches WHERE source = 'file' AND row_count > 10000`
  lists them.

### When an import fails (0147)
`503`, with one of two codes. The log line `settlement file import not finished` has the SQLSTATE and the error's class.

| Code | When | The passkey approval |
|---|---|---|
| `not_stored` | It is certain that nothing was stored: no connection was free, or the database itself reported that it stopped or refused the import and had not been asked to commit it | not used |
| `outcome_unknown` | The connection broke, or the answer to the commit did not arrive | unknown |

After `outcome_unknown` wait one minute, choose the same file, unchanged, and check it: `already_imported` means that it is stored.
Otherwise import it again; the same file is never stored twice. A check that fails stored nothing.

### The two indexes (0147)
`ledger_entries_payment_idx` serves the search for each line's payment, `ledger_entries_streamer_idx` the payout figures and
holds of one creator. The migration builds them in its own transaction. Meanwhile the ledger can be read and payments are
confirmed; writing to the ledger waits. Stop the ledger poster's timer first: the migration waits at most 10 seconds for its
lock, and otherwise fails and changes nothing. The downgrade drops both indexes and nothing else.

## Column mapping: PROVISIONAL
Every batch is stored with `mapping = 'provisional'`. The parser (`app/ledger/settlement_import.py`) was written from Stripe's
documented payout-reconciliation (itemised) columns and Razorpay's documented settlement-reconciliation API fields and sample
arithmetic. **Razorpay's Dashboard CSV column list is not in its documentation**, and Stripe's balance-transaction currency
when charge and settlement currencies differ is not stated. It is frozen against real exported files or API responses **before
any non-draft use**; until then a result is evidence for review, not for any decision.
- Razorpay (`razorpay-recon-1`): required `entity_id`, `type` (`payment`, `refund`, `adjustment`, `transfer`), `settlement_id`,
  `currency`, `credit`, `debit`, `amount`; optional `fee`, `tax`, `settlement_utr`, `payment_id`, `settled_at`, `created_at`,
  `settled`, `on_hold` (a file without the `on_hold` column leaves the hold unknown, so its lines of foreign donations are `pending`, 0122). Per the documented sample, `credit` is **net** of fee and tax (97100 = 100000 - 2900) and `debit` gross
  of them, so for payments and refunds **gross is `amount`** and the file is refused if `credit` is not `amount - fee - tax`
  (payment) or `debit` not `amount + fee + tax` (refund). Transfers and adjustments are never compared: their signed
  credit/debit is the net and the gross is derived (the sample's own figures for them do not add up). `settled` is the column
  if present, else **inferred from a non-empty `settled_at`** (provisional). A refund must name its payment.
- Stripe (`stripe-itemised-1`): `automatic_payout_id`, `balance_transaction_id`, `reporting_category`, `currency`, `gross`,
  `fee`, `net`; optional `payment_intent_id`, `created`, `available_on`, `customer_facing_amount` and `_currency`,
  `exchange_rate`. `net` must equal gross - fee. A row with no payout id refuses the file. A row in a payout report is
  recorded `available` (provisional). An unknown category refuses the file. That includes a **failed refund**'s returned
  money: a `refund` line must be negative (0094's row check), so it has no kind yet. The automated sync (0099) refuses such
  a payout whole and reports it (`unknown_type` or `bad_row`, by the category Stripe gives it, not confirmed yet). An
  `exchange_rate` with more than 8 decimals is refused the same way (`bad_row`). The sync leaves `customer_facing_amount` empty: its sign for refunds and
  disputes is not documented, so a file import after a sync of the same payout can report a conflict.

## Custody of the original file (owner)
The database keeps **no copy** of an imported file, only its SHA-256, size, provider, label and period. The owner keeps the
original: **encrypted, off the database, on the PC and in the private R2 bucket, with the same GPG recipient as the off-site
backups, each object named by its SHA-256** (`<sha256>.<ext>.gpg`). Never in Git, chat or an email.

## After a whole-database restore (re-apply)
A restore drops the batches imported and the receipts entered after its point. Two rows in the mandatory table of
`docs/backup-recovery.md`:
1. **Imported files**: for each object in the custody store, decrypted by the owner, import it with `expected_sha256` set to
   **the SHA-256 in its name**. A file that does not hash to its name is refused (`sha256_mismatch`); an object whose name is
   not a SHA-256 the custody store holds is not imported at all. Compare `GET .../batches` with the custody listing; any stored
   hash the custody store lacks is a finding.
2. **Receipts** are the owner's own entries and have **no file**: re-enter each from the bank statement (a receipt's bank
   reference is unique, so a repeat is refused rather than doubled), with the recorded owner's passkey. The bank statements are
   the record. Record the owner row again first if the restore dropped it (0090).
   An imported file alone no longer counts for a foreign or a Stripe donation (0122): the settlement sync must have read
   those settlements again before their lines are compared.
3. As the owner run `SELECT public.ledger_settlement_rematch(NULL, NULL);` and
   `SELECT public.ledger_settlement_reconcile('razorpay', NULL);` (and `'stripe'`) to re-evaluate everything.
4. As the owner run `SELECT public.ledger_fx_settle_pending(1000);`, then
   `SELECT public.ledger_fx_shares_settle_pending(1000);`, each until it settles nothing more (0098, 0122).
   The second also records what each refund really cost, once its own line is settled. Until receipts can be verified
   (above), both leave every foreign donation unsettled.

Until then those payments read as unsettled and those donations are withheld from payouts (L-FX-1): fail closed.

## Checker
`python -m app.ledger.check` (version L1.4) adds **L8**: every match that names a ledger entry names the real
`gross_recognized` entry of its donation, for the line's provider and payment id. Findings are match ids.

## Platform reserve (migration 0101): records only
What HyperChat sets aside of its own money: how much was added, released or corrected, why, on what evidence and on
whose approval. Nothing is paid or moved, and no creator, agency or payout figure reads it. INR paise.

There is no route or screen. Only the schema owner may write, with psql, in a normal (READ COMMITTED) transaction:

- **First the limits:** `SELECT public.ledger_platform_reserve_limits_set(min, max, max_movement, NULL, 'reason');`
  `NULL` means from now; a later date is accepted, a past one is not. The table ships empty, and every movement is
  refused (`limits_unset`) until a row is in force.
- **Then a movement:** `SELECT * FROM public.ledger_platform_reserve_record('fund', 500000, 'reason', 'evidence
  reference', 'the evidence file SHA-256', 'approval reference');` `fund` is positive, `release` negative, `adjust`
  either.
- **One approval, one movement.** The same approval with the same values answers `already_recorded`; with any different
  value `approval_conflict`. Nothing is written in either case. One evidence file may support several approvals.
- Other refusals: `over_movement_limit`, `insufficient` (the balance would fall below zero), `above_max`,
  `bad_request`. Falling below the minimum is allowed and shown.
- **The position:** `SELECT * FROM public.ledger_platform_reserve_position(now());` gives the balance, the limits in
  force, `o_below_min` and the totals per kind. `hyperchat_readonly` may read both tables.

Rows are append-only, for the owner too: correct a mistake with an `adjust` movement and its own approval.

## The creator fee: who may change it, and its history (0102)
`ledger_creator_rate_set` (0067) is the only writer of `ledger_creator_rates`. Since 0102 the database itself refuses a
change unless the acting administrator's own passkey grant was consumed **in the same transaction**, for exactly this
creator, fee, start and reason. That holds while step-up enforcement is `draft` too.

| Result | Meaning |
|---|---|
| `step_up_required` | no grant was consumed in this transaction (none presented, spent or expired) |
| `not_authorized` | the actor is not an active administrator, or the grant is another administrator's |
| `effective_too_far` | the start is more than 366 days (8784 hours) after now; exactly 366 days is allowed |
| an `insufficient_privilege` error | a grant was consumed, but for another creator, fee, start or reason |

- `GET /api/v1/admin/ledger/creators/{streamer_id}/fee-rates?limit=&offset=` shows an administrator the fee history,
  newest start first, the default fee and the fee in force now. `has_grant` is false only for a fee set before 0102.
- The 366-day limit is checked only for a new change. A start stored earlier stays, however far away it is.
- A donation keeps the fee in force at its checkout. Nothing already posted is recalculated.
- L-FEE-2 (the owner's list of creators with a fee other than the default) is still required before activation.

## The payable balance, read only (0111)
`hyperchat_readonly` may run `ledger_payout_figures(creator, as_of)`, the one calculation of a creator's payable balance
(0075), and the rounding rule it calls (`ledger_rule_tds`). So V2's own figure can be compared with V1's without a second
copy of the calculation.

- Both run with the caller's rights and cannot write. The role sees nothing that its own SELECT rights do not already
  give it, and it gets no build, batch, approval or export function.
- The figure is a calculation, not a decision to pay. It knows no V1 payout: a donation that V2 processed and V1 paid is
  still in it. V2 pays nothing before the payout cutover gate (P-11) has passed.
