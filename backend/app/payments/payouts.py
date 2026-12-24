"""Payout batch walker, SHADOW ONLY (migration 0090).

    HYPERCHAT_LEDGER_DSN='host=... dbname=... user=<a login role in hyperchat_ledger>' \\
        python -m app.payments.payouts walk --as-of 2026-12-31T18:30:00Z
        python -m app.payments.payouts expire

First ledger_payout_walk_prepare expires open batches past their approval window and voids stale unbatched
instructions (so neither keeps a creator's balance deducted). Then it evaluates every candidate creator with ledger_payout_shadow_build (0075), ONE CREATOR PER TRANSACTION so one failure
never rolls back another's evidence (the build itself records a 'blocked' row and a critical alert), then closes the
period into a batch with ledger_payout_batch_close. A re-run of the same as_of skips creators already evaluated.
Nothing here pays: a batch is approved, rejected and manifested by admins through the step-up bound admin routes.
Not scheduled (no timer): a manual shadow operation until G5 and a separate cutover authorization. The login role it
runs as is the ledger-poster runtime's (design Q3); hyperchat_ledger itself is NOLOGIN.

Nothing at all is written while W4's payout gate (0084) is closed for every provider: the walk refuses before it starts,
and ledger_payout_batch_close refuses the same way (LB-0090). A creator with a payout block in force at the close gets an
excluded line, its instruction voided, so the amount stays owed for a later walk.

`expire` (0142) only records the expiry of overdue batches, with closed gates too. It gives no amount back: that stays with
the next walk while a gate is open (docs/operations/payout-expiry.md). Every execution needs its own approval.

Exit codes: 0 closed, empty or recorded, 1 a creator's evaluation raised (the rest still ran; no batch closed), 2 refused.
"""

import argparse
import os
import sys
from datetime import datetime

import psycopg

DSN_ENV = "HYPERCHAT_LEDGER_DSN"


def _as_of(text: str) -> datetime:
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise argparse.ArgumentTypeError("--as-of needs a timezone (e.g. Z)")
    return value


def walk(conn: psycopg.Connection, as_of: datetime, out=sys.stdout) -> int:
    """Build every candidate, one transaction each, then close the batch. Returns the exit code."""
    with conn.transaction():  # the close re-checks it under the payout lock (a gate that closes meanwhile refuses there)
        gate_open = conn.execute("SELECT COALESCE(bool_or(g.ok), false) FROM public.payment_payout_gate() g").fetchone()[0]
    if not gate_open:
        print("refused: the payout gate is closed for every provider; nothing was written", file=out)
        return 2
    with conn.transaction():
        expired, swept = conn.execute("SELECT o_expired, o_swept FROM public.ledger_payout_walk_prepare(%s)",
                                      (as_of,)).fetchone()
    print(f"prepared: {expired} batch(es) expired, {swept} stale instruction(s) voided", file=out)
    with conn.transaction():
        candidates = [r[0] for r in conn.execute(
            "SELECT o_streamer_id FROM public.ledger_payout_walk_candidates(%s)", (as_of,)).fetchall()]
    outcomes: dict[str, int] = {}
    failed = 0
    for streamer_id in candidates:
        try:
            with conn.transaction():
                outcome = conn.execute("SELECT o_outcome FROM public.ledger_payout_shadow_build(%s, %s)",
                                       (streamer_id, as_of)).fetchone()[0]
        except psycopg.Error as exc:  # never the creator's figures: the class of failure only
            failed += 1
            print(f"creator {streamer_id}: {type(exc).__name__}", file=out)
            continue
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    print(f"evaluated {len(candidates)}: " + ", ".join(f"{k} {v}" for k, v in sorted(outcomes.items())), file=out)
    if failed:
        print(f"{failed} evaluation(s) raised: batch not closed; fix and re-run the same --as-of", file=out)
        return 1
    with conn.transaction():
        result, batch_id = conn.execute("SELECT o_result, o_batch_id FROM public.ledger_payout_batch_close(%s)",
                                        (as_of,)).fetchone()
    print(f"batch: {result}" + (f" {batch_id}" if batch_id is not None else ""), file=out)
    return 0 if result in ("closed", "empty") else 2


def expire(conn: psycopg.Connection, out=sys.stdout) -> int:
    """Record the overdue batches as expired, nothing else. Returns the exit code."""
    try:
        with conn.transaction():
            count = conn.execute("SELECT public.ledger_payout_expire_batches()").fetchone()[0]
    except psycopg.errors.LockNotAvailable:
        print("refused: another payout action or a payment update is in progress; nothing was written", file=out)
        return 2
    print(f"recorded: {count} batch(es) expired; the amounts stay held until the next walk with an open gate", file=out)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.payments.payouts")
    sub = parser.add_subparsers(dest="command", required=True)
    w = sub.add_parser("walk", help="evaluate every creator for one period and close it into a shadow batch")
    w.add_argument("--as-of", required=True, type=_as_of)
    sub.add_parser("expire", help="record the expiry of overdue batches; gives no amount back")
    args = parser.parse_args(argv)
    dsn = os.environ.get(DSN_ENV)
    if not dsn:
        print(f"{DSN_ENV} is not set", file=sys.stderr)
        return 2
    with psycopg.connect(dsn, autocommit=True) as conn:
        return expire(conn) if args.command == "expire" else walk(conn, args.as_of)


if __name__ == "__main__":
    sys.exit(main())
