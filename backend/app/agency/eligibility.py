"""Partner Program G2 (9004): one pass of the agency commission eligibility writer. The ledger poster's unit calls it
after its postings (coordinator Q3); nothing schedules it here. Off by default (HYPERCHAT_AGENCY_ELIGIBILITY_ENABLED),
and the database refuses on its own while the 'eligibility' switch record is off or funds control is unconfirmed.

    python -m app.agency.eligibility [--max N]

Exit 0: done or disabled; 2: refused to start (wrong role or bad --max)."""

import argparse
import asyncio
import json
import logging
import sys

log = logging.getLogger(__name__)
ROLE = "hyperchat_ledger_poster"  # 9004 POSTER_ROLE: the only role with EXECUTE on the pending walker
MAX = 1000


async def run_once(connect, limit: int) -> dict:
    """Every page, one transaction each (autocommit: one statement each), until the database says it is done. A page
    visits at most `limit` accruals, so one transaction's locks stay bounded and an ineligible accrual never starves a
    later one."""
    totals: dict = {}
    after = None
    async with connect() as conn, conn.cursor() as cur:
        while True:
            await cur.execute("SELECT public.agency_commission_eligibility_post_pending(%s, %s)", (limit, after))
            page = (await cur.fetchone())[0]
            for reason, n in page["counts"].items():
                totals[reason] = totals.get(reason, 0) + n
            if page["last"] is None:
                return totals
            after = page["last"]


async def run_cli(settings, argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.agency.eligibility")
    parser.add_argument("--max", type=int, default=100)
    args = parser.parse_args(argv)
    if not 1 <= args.max <= MAX:
        print(f"refused: --max is between 1 and {MAX}", file=sys.stderr)
        return 2
    if not settings.agency_eligibility_enabled:
        print("agency eligibility: disabled (HYPERCHAT_AGENCY_ELIGIBILITY_ENABLED is not true); nothing is eligible")
        return 0
    if settings.db_user != ROLE:  # never the API's credential
        print(f"refused: HYPERCHAT_DB_USER must be {ROLE}", file=sys.stderr)
        return 2
    from app.cli import connection_factory
    counts = await run_once(connection_factory(settings), args.max)
    log.info("agency eligibility", extra={"counts": counts})
    print(f"agency eligibility: {json.dumps(counts, sort_keys=True)}")
    return 0


def main() -> int:
    from app.core.config import get_settings
    from app.core.logging import configure_logging
    settings = get_settings()
    configure_logging(settings.log_level)
    return asyncio.run(run_cli(settings))


if __name__ == "__main__":
    raise SystemExit(main())
