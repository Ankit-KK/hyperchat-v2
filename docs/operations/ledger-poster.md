# Ledger poster (shadow only)

`python -m app.ledger.poster` is the only process that calls the shared ledger's writers. Before it existed, the
0067 and 0073 posting functions had no caller (audit 2026-12-06, 6.1B), so `ledger_entries` held no V2 data, and the
W6 shadow comparison and G5 had nothing to compare. Nothing here pays, settles or cuts over: every entry is
`mode = 'shadow'`.

## What a pass does

One pass per start of `hyperchat[-prod]-ledger-poster.service`, every 15 minutes (`.timer`). It runs as the role
`hyperchat_ledger_poster`, from its own OS user (`hyperchat[-prod]-ledger`).

Migrations 0087 and 0096 create that role's rights: LOGIN, EXECUTE on the three pending walkers
below, and nothing else (no table, no single-donation writer, no payout build, never 0083's ungated Stripe walker). 0067's `hyperchat_ledger` stays NOLOGIN as 0067 pins it. The
walkers are SECURITY DEFINER and call the writers as the owner, so the poster never needs EXECUTE on the writers
themselves.

The steps run in a fixed order, each in bounded batches:

| Step | Walker | Posts through | Postings |
|---|---|---|---|
| `ledger` | `ledger_post_pending(n)` (0067) | `ledger_post_donation` | recognition of a settled V2 Razorpay donation, and each PAY-15 reversal step (refund, dispute, revert) |
| `stripe` (only when enabled, below) | `ledger_post_stripe_pending_gated(n)` (0096) | 0083's `ledger_post_stripe_pending` -> `ledger_post_stripe_donation` | recognition of a paid V2 Stripe attempt with its provisional FX record, and its reversals |
| `agency_commission` | `agency_commission_post_pending(n)` (0073) | `agency_commission_post` | commission accrual (on hold until G7) and its reversals |

The commission step runs last because it accrues on every recognized donation, Razorpay's and Stripe's.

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

## Stripe postings: two gates, both off by default (M-LB1, migration 0096)

Deploying the release posts nothing Stripe. Both gates must be open:

1. **Gate 1, the owner's database switch (authoritative).** `ledger_stripe_posting_switch` is append-only for every
   role, the owner too. The newest row is the state, and no row means off; the migration inserts none. Only
   `ledger_set_stripe_posting(on, operator, approval_reference, reason)` writes it, and only the owner may run it
   (psql, after the owner's go). It refuses a blank approval reference, and refuses to switch on without a stripe
   `ledger_payout_rules` row. While it is off, the gated walker returns `{"disabled": 0}` and touches nothing.
2. **Gate 2, the setting.** With `HYPERCHAT_LEDGER_POSTER_STRIPE_ENABLED=false` (the default) the poster issues no
   Stripe SQL at all. Changing it is a DEV/production configuration change that needs its own approval.

Activation order: the owner's go, then a switch row with its approval reference, then the setting and a poster
restart. Deactivation: either gate off (the switch is the one that holds whatever the environment says). Posted rows
stay: the ledger is append-only and shadow. Since 0122 each Stripe foreign
donation is withheld from payouts until its shares are final, which needs settlement evidence Stripe does not have yet.

```sql
-- the owner, after the go (example values)
SELECT public.ledger_set_stripe_posting(true, '<operator>', '<approval reference>', '<why, 10-500 characters>');
SELECT enabled, changed_at, operator, approval_reference FROM public.ledger_stripe_posting_switch ORDER BY id DESC LIMIT 1;
```

## Final exchange-rate shares: a switch, and no caller yet (migration 0122)

The poster's role may run `ledger_fx_shares_pending_gated(max)`. It answers `{"disabled": 0}` until the owner runs
`ledger_set_fx_shares(true, max_rate_change_bp, operator, approval_reference, reason)`; the newest row of the append-only
`ledger_fx_shares_switch` is the state and no row means off. `max_rate_change_bp` (1 to 10000 basis points) is how far a
final rate may be from the recorded one: required to switch on, the newest one given stays in force, and without one
nothing settles. `ledger_set_fx_shares(false, <limit>, ...)` records a limit without switching anything on. The poster program does not call it yet: that is a separate
change. Until then the owner runs the two steps by hand (`docs/ledger-settlements.md`).

## Held funds of rejected donations: a switch, and no caller yet (migration 0123)

The poster's role may run `ledger_held_pending_gated(max)`. It answers `{"disabled": 0}` until the owner runs
`ledger_set_held_funds(true, operator, approval_reference, reason)`; the newest row of the append-only
`ledger_held_funds_switch` is the state and no row means off. Only donations booked after the first switch-on are moved.
Payouts withhold pending and rejected donations whatever the switch says (`docs/payments-api.md`).

## The alert of a pass whose hold history was not recorded (migration 0145)

The poster's role may run `ledger_fx_hold_alert()`. It has no arguments and writes one fixed critical alert
(`fx_hold_history_failed`), at most one an hour; it is the only alert this role can write. The poster calls it for SQLSTATE
`HH145` only, in a new connection, and exits 1 as for every other database error. If the alert cannot be written, it logs
that and still exits 1.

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
