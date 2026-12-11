# Ledger poster (shadow only)

`python -m app.ledger.poster` is the only process that calls the shared ledger's writers. Before it existed, the
0067 and 0073 posting functions had no caller (audit 2026-12-06, 6.1B), so `ledger_entries` held no V2 data, and the
W6 shadow comparison and G5 had nothing to compare. Nothing here pays, settles or cuts over: every entry is
`mode = 'shadow'`.

## What a pass does

One pass per start of `hyperchat[-prod]-ledger-poster.service`, every 15 minutes (`.timer`). It runs as the role
`hyperchat_ledger_poster`, from its own OS user (`hyperchat[-prod]-ledger`).

Migration 0087 creates that role's rights: LOGIN, EXECUTE on the two pending walkers below, and nothing else (no
table, no single-donation writer, no payout build). 0067's `hyperchat_ledger` stays NOLOGIN as 0067 pins it. The
walkers are SECURITY DEFINER and call the writers as the owner, so the poster never needs EXECUTE on the writers
themselves.

The steps run in a fixed order, each in bounded batches:

| Step | Walker | Posts through | Postings |
|---|---|---|---|
| `ledger` | `ledger_post_pending(n)` (0067) | `ledger_post_donation` | recognition of a settled V2 Razorpay donation, and each PAY-15 reversal step (refund, dispute, revert) |
| `agency_commission` | `agency_commission_post_pending(n)` (0073) | `agency_commission_post` | commission accrual (on hold until G7) and its reversals |

The commission step runs after the ledger step because it accrues only on what the ledger has recognized.

- **Off by default.** The poster does nothing unless `HYPERCHAT_LEDGER_POSTER_ENABLED=true`
  (`deploy/ledger-poster.env.example`).
- **Role checks.** It exits 2 when `HYPERCHAT_DB_USER` is not `hyperchat_ledger_poster`, or when the live session's
  `current_user` is not `hyperchat_ledger_poster`.
- **Bounded.**
  - A batch posts at most `HYPERCHAT_LEDGER_POSTER_BATCH` donations (default 100).
  - A step stops after a short batch, or after `HYPERCHAT_LEDGER_POSTER_MAX_BATCHES` batches (default 10).
  - Refused and held donations are skipped, never retried in a loop.
  - A batch must fit the role's `statement_timeout`. If it does not, the timeout rolls the whole batch back, so lower
    the batch size.
- **Idempotent and resumable.**
  - Each writer takes the ledger's per-donation advisory lock and posts each fact once (`source_version` is the
    watermark). Each walker selects only what is not yet posted, so a re-run posts nothing.
  - Each batch is its own transaction, so a crash loses at most the open batch, and the next pass resumes.
- **Logs.** Each line carries the step, the postings, the batches and the outcome codes with their counts (for
  example `recognized`, `held`, `refused_rule_bounds`), or an SQLSTATE on failure. It never logs a donation,
  creator or payment id.

### Not scheduled here

- **Payout build (0075).** `ledger_payout_shadow_build(streamer, as_of)` evaluates one creator. `hyperchat_ledger_poster`
  cannot list creators, so the poster does not call it. It stays an operator action at the end of each G5 shadow
  period. Scheduling it would need an enumerating definer, which means a migration.
- **Stripe.** W7's posting writers (migration 0083) will be appended to `STEPS` in `app/ledger/poster.py` in a
  follow-up, after 0083 merges. Until then the poster calls no Stripe writer.

## How it feeds W6 and G5

1. The poster keeps `ledger_entries` current with PAY-15, at most one timer interval behind.
2. `python -m app.ledger.check` (as `hyperchat_readonly`) proves L1–L6 on what was posted. A donation the poster has
   not reached yet is reported as `behind`, not as a violation. Run it before each comparison.
3. `python -m app.ledger.shadow --export DIR --owner-inputs FILE` (W6, `docs/operations/ledger-shadow-g5.md`) joins
   V1's export to these entries per creator and V1 payout period.
4. **OD-L4 (two clean shadow periods)** is met when the report's trailing run of clean, consecutive periods is at
   least 2. For a period to count, the poster must have run through its end and the checker must be clean.
5. G5 then decides on the evidence. Nothing in this flow activates payouts or makes the ledger authoritative.

## Install (owner go required; repo only today)

1. Create the OS user `hyperchat[-prod]-ledger`, with no login shell and only its own group.
2. Create its tree: `install -d -o root -g <user> -m 750 /opt/<user> /opt/<user>/releases`.
3. **Do this before the next `release-trees.sh switch`.** The tool now includes this tree, and refuses to switch while
   the tree is missing.
4. Install `/etc/<user>/ledger-poster.env` (`root:<user> 0640`) and the two units. Install the `pg_ident` row and the
   `roles.sql` change (both in this PR).
5. Run `deploy/check_isolation.sh dev|prod`.
6. Enable the timer only with the switch still `false`. Flip the switch on the owner's go.
