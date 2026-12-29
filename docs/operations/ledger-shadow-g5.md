# Ledger shadow comparison for G5 (`app.ledger.shadow`)

The read-only comparison of the legacy V1 (Supabase) payouts against the V2 shared ledger. The ledger becomes payout
authority only after this passes G5 (decision register 2026-12-05: OD-L4 two clean periods, L-FX-1, L-FEE-2,
L-ACCT-1). The module docstring is the full contract; this page lists what the run needs and what is still unverified.

```
python -m app.ledger.shadow --export DIR --owner-inputs FILE --as-of TIME
```

- `TIME` is the moment the V1 export was cut at: ISO 8601 with an offset, for example `2026-12-01T00:00:00+05:30`, and not in the future. V2's payable balance is calculated at that time. The report records it with the snapshot's time, the migration head and the SHA-256 of every input file.
- Migration 0111 must be installed. Without its grant the run ends with exit `2`.

- Exit `0`: the run is clean. `1`: something is blocked or unclassified. `2`: the input is refused or the database could not be read; nothing was compared and no report is printed.
- The tool never connects to Supabase, writes nothing, and prints no payout figure or balance, only differences.
- V2 is read as `hyperchat_readonly` in one `REPEATABLE READ, READ ONLY` snapshot. A donation posted while it runs is seen by all reads or by none.
- The tests use synthetic fixtures only.

**Gate P-9 bars real use (owner, 2026-12-15).** Until all its items are met the tool is not used on real data, no period it reports counts toward the two clean periods of OD-L4, and no ledger cutover decision relies on it. Items 1 to 4 (every creator is compared) are met here. Item 5, V2's payable balance, is implemented here; it counts as met only after its database tests have passed in CI, 0111 is installed and the owner has accepted it. Meeting the gate does not itself allow a run on real data: that is a separate owner go.

## The V1 export it reads (DIR/<name>.csv)

Every column below is **provisional**. The names come from the G5 findings §F.2 (2026-12-03), and no V1 row export exists
yet. A missing file or column refuses the run.

| File | Columns | Used for |
|---|---|---|
| `creators.csv` | `id`, `slug`, `platform_fee`, `status` | maps V1 creators to V2 streamer slugs; detects 0 % and 10 % creators; any `status` but `active` is a V1 payout restriction |
| `transactions.csv` | `id`, `creator_id`, `razorpay_payment_id`, `razorpay_account`, `currency`, `amount`, `net_amount`, `amount_inr`, `net_amount_inr`, `platform_fee`, `status`, `refunded_amount` | the per-donation figures, joined on `razorpay_payment_id` = V2 `provider_payment_id` |
| `payouts.csv` | `id`, `creator_id`, `period_start`, `period_end`, `status`, `net_amount` | the creator-periods, the OD-L4 calendar, paid or draft, and the INR total V1 pays |
| `payout_payments.csv` | `payout_id`, `transaction_id` | which transactions a payout paid |
| `payout_deductions.csv` | `payout_id`, `amount` | a deduction makes its period unclassified (L-ADJ-1) |
| `currency_rates.csv` | `currency`, `rate` | the V1 static rates an L-FX-1 explanation must reproduce |

## The owner's inputs (FILE, JSON; kept outside the repository)

```json
{"format": "hyperchat-shadow-owner-inputs/1",
 "l_acct_1": {"accounts": [{"label": "A", "key_id": "rzp_live_...", "live": true, "v2_account": "primary"}]},
 "l_fee_2":  {"creators": [{"slug": "...", "decision": "keep"}]}}
```

**L-ACCT-1** lists every V1 Razorpay account label, with:
- its key id. Only `rzp_live_`/`rzp_test_` key ids are accepted, never a secret;
- whether it is live;
- for a live account, the V2 account it maps to.

**L-FEE-2** has one entry for each creator at 0 % or 10 %. The fee can be on the creator or on any of its transactions. The decision is one of:
- `keep`: compared at the V1 rate;
- `11`: compared, so V2's default 11 % has to agree with V1's figures;
- `exclude`: not compared. The creator's periods show as `excluded`.

The run is refused when:
- the file, a section or a key is missing or unknown;
- no account is live;
- a V1 transaction names an account that is not listed or not live;
- a custom-rate creator has no decision;
- a decision names a creator that is not at 0 % or 10 % in the export (a typo can never exclude an 11 % creator).

No decision ever excuses a difference. Both values are still owed by the owner (register §0.4).

## Classes

The full definitions are in the docstring.
- **`exact_match`**: every figure, the currency, the creator and the account agree.
- **`explained_difference`** (L-FX-1): a foreign donation, explained only when the INR difference fully reconciles. The figures in the payment currency must be identical. V1's INR figures must recompute exactly from one listed V1 rate, and V2's from the donation's snapshotted provisional ECB rate (its evidenced settlement rate once 0122 made the shares final) and the OD-L1 rule. The row carries the evidence.
- **`mismatch`**: any other difference, including an unexplained foreign one.
- **`unclassified`**: an open decision or missing evidence.

## What is compared

| Compared | V1 | V2 | Not clean when |
|---|---|---|---|
| Donations | gross and creator share | `ledger_entries`, net of reversals | any figure, currency, creator or account differs |
| Refunds and disputes | `refunded_amount` (a `refunded` row with none counts in full) | `donation_reversals.applied_reversed_paise` (refunds and lost disputes) | the amounts differ: `mismatch`. A partial refund that agrees stays `unclassified` (item 3 below) |
| Open disputes and holds | none: V1 records no disputes | `payment_payout_blocks` | V2 withholds the donation: `unclassified`, with the reasons |
| Payouts, paid and draft | `net_amount` and the links | none: V2 has paid nothing | the total is not its donations less deductions, a donation is in two payouts or in another creator's payout: `mismatch`. A linked transaction is not in the export, the status is unknown, or V1 paid a donation refunded since: `unclassified` |
| Creator balance | sum of the creator share | the creator's ledger total, read on its own | money that no compared donation carries: `mismatch`. V2 adjustments: `unclassified` (L-ADJ-1) |
| V2 instructions | V1 still pays everyone | unvoided `instructed` rows | any exists: `unclassified`, because the same money would be instructed twice |
| Payable balance | all creator shares less deductions | `ledger_payout_figures(creator, TIME)`, plus what V2 instructed before | see the next section |
| Restrictions | creator `status` | creator not `active`, or an open KYC payout hold | on one side only: `mismatch`. On both: `unclassified`, because the reasons cannot be compared |

The last four rows are per creator. `creators` holds every creator of either system, also one with no donation or payout, except those the owner excluded (L-FEE-2). One that is not clean is listed under `blocked` with the period `creator`. `balance_difference_inr_paise` splits V2 minus V1 into what FX explains, what the blocked donations carry, and what nothing explains.

**A creator only one system has** is always listed in `one_system`. With a donation (also one the ledger lacks), a payout, a balance, an adjustment, an instruction or a restriction it is `unclassified` and blocks. With none of these it is `one_system_idle`: reported, not blocking. A V2 creator still in onboarding is not `active`, so it counts as restricted and blocks.

Every `mismatch` or `unclassified` creator-period is listed under `blocked`, because it blocks that creator's payout for the period.

**OD-L4:** `od_l4` lists the V1 payout periods in order, each clean or not. It counts the trailing run of adjacent clean periods. It is `met` only when that run is at least 2 and the whole run is clean. A clean period with a draft payout is not over: it neither counts nor breaks the run.

## The payable balance (gate P-9 item 5)

`payable` has one row for every V2 creator the owner did not exclude. The tool calls the payout calculation itself (0075) and keeps no second copy of it. V2's balance is cumulative and a V1 payout covers one period, so the balance is compared with all of V1's creator shares, never with one payout.

| Finding | Class |
|---|---|
| The balance is not the sum of its parts | `mismatch` (`parts`) |
| Ledger money is neither payable nor withheld although the rule in force holds nothing back, or the figure is above the ledger | `mismatch` (`ledger_total`) |
| A difference from V1 that FX does not explain | `mismatch` (`payable`) |
| A part V1 has no counterpart for is not zero: withheld (a hold, an open dispute, a donation that is not approved, or a foreign one without its final rate), not due (holdback, or a provider rule that is closed), creator reserve, adjustments, fee waivers, V1 deductions, instructed before, carry-forward | `unclassified` |
| Another provider's money is payable, the payout gate is closed, a fee is above 11 %, V2 posted an entry after `TIME`, or there is no figure | `unclassified` |

- Every part is checked on its own, so parts that cancel each other out still show.
- A part is reported as "not zero", never with its amount. `difference_inr_paise` is V2's ledger total at `TIME` minus V1's shares. **Together with the V1 export it reveals V2's ledger total, so keep the report as owner-only evidence.**
- A row that is not clean is listed under `blocked` with the period `payable`. A donation that differs therefore blocks its period and the creator's payable balance.
- `not_payable_now` lists what else stops a payout at this moment: creator status, KYC hold, an incomplete ledger, an open payout block.
- `not_checked_here` lists what the read-only role or this tool cannot judge: missing or unverified payout accounts, an account hold after changed settlement evidence (0122), and payout safeguards that are not installed yet (0123).
- The creator reserve is money kept back from a creator. It is not HyperChat's own platform reserve.
- The balance does not know what V1 already paid. A clean result is therefore no permission to pay (gate P-11).

## Zero balance or missing data

No ledger entry is a zero balance only when nothing is missing. `v2_ledger` lists every paid V2 donation, Razorpay or Stripe, that is not plainly posted, by creator, provider (`razorpay` or `stripe`), state, count and donation id (no donor data):

| State | Figures | Meaning |
|---|---|---|
| `not_posted` | incomplete | paid, but not in the ledger: the poster has not run, or refused it. The same rule as `behind` in `python -m app.ledger.check` |
| `outside_poster_scope` | incomplete | paid, but without the account, order id or payment id (for Stripe also the intent) that its poster needs, so no poster takes it |
| `reversal_behind` | incomplete | accounting changed the refund or dispute amount and the ledger has not followed, or refused to |
| `held_behind` | incomplete | accounting holds the donation and the ledger does not equal the amount accounting applied |
| `invalid` | incomplete | its entries break a rule of `app.ledger.check` |
| `held` | complete | accounting holds the donation, and the ledger equals the amount accounting applied |

- **Any incomplete donation blocks the whole run** (`ok` false, exit `1`), also when V1 does not know the creator or the owner excluded them.
- While one exists, no period is clean, so none counts toward the two clean periods of OD-L4.
- `zero_creators` lists the creators whose balance is really zero: nothing is missing, what is posted nets to zero for Razorpay and for Stripe, and there is no adjustment.
- Imported legacy donations are not missing: the ledger never holds them (PAY15-D8).

## Not compared

- **Stripe amounts.** V1 never took Stripe. If a payout rule makes Stripe money payable, the creator's payable balance is `unclassified`. A Stripe donation that is missing or incomplete in the ledger still blocks, also while the switch for Stripe posting is off. A creator known only to V2 whose only fact is a complete Stripe balance is `one_system_idle`, but not in `zero_creators`.

## Still unverified (each closes against the real export, G5 §3.6)

1. Every V1 column name and file shape (item 1). No row export has been supplied.
2. The payout calendar (item 8). The tool assumes `YYYY-MM-DD` dates with an inclusive end, so "adjacent" means the next period starts the day after. It refuses any other date shape.
3. Partial refunds with V1 `status` still `pending` (item 3). These are reported `unclassified`, never compared.
4. The `currency_rates` history (item 6). An explanation needs V1's INR to reproduce from a rate in the export, so a rate V1 used but later overwrote makes the donation a blocking mismatch. That fails closed.
5. The 97 legacy bank payouts with no linked transactions (item 5). These are reported `unclassified`.
6. V2's ledger admits only account `primary` (0067). A second live V1 account mapped to anything else can never match until the ledger widens.
7. **Settlement FX:** the explained class reconciles V1's static rate against V2's basis at that moment: the provisional ECB snapshot, or the evidenced settlement rate once the shares are final (0122). Before that the foreign donation is withheld, so the creator's payable balance is `unclassified`.
8. **`v2_only`:** V2 is read live while the export is a snapshot. A V2 donation made after the export, or not yet linked in V1, shows as `v2_only` and keeps the run not-ok until the export covers it.
9. **Status values and the payout total.** The tool assumes `active` for creators, `paid` and `draft` for payouts, and that `net_amount` is the INR total after deductions. Any other value or rule blocks; it is never read as clean.
10. **The cut-off time.** The expected export has no transaction time, so the tool cannot check that the export was cut at `TIME`. V2 counts a donation from the moment it is posted to the ledger, a little after the payment. A donation around `TIME` that only one side counts shows as a difference and blocks.
11. **Old times.** Holds, voids, open disputes and the moderation status are read as they are now. A run for an old `TIME` cannot be repeated exactly later.
