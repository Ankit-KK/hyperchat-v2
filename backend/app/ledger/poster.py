"""The ledger poster (shadow only): python -m app.ledger.poster, one pass per start (hyperchat-ledger-poster.timer).

It is the only caller of the ledger's writers, as the role hyperchat_ledger_poster (migration 0087: LOGIN, EXECUTE on
the two pending walkers only, no table access; 0067's hyperchat_ledger stays NOLOGIN). Each step calls a pending walker that finds its own work and posts through the single-donation
writer under the ledger's advisory lock:
  1. ledger_post_pending(n)             (0067) recognitions and PAY-15 reversals -> ledger_post_donation
  2. agency_commission_post_pending(n)  (0073) commission accruals and reversals -> agency_commission_post
Commission follows the ledger (it accrues only on what the ledger recognized), so the order is fixed.

Idempotent and resumable: the writers post each fact once and the walkers skip what is posted, so a re-run is a
no-op and a crash loses at most the open batch (each call is its own transaction on an autocommit connection).
Bounded: a batch posts at most `batch`; a step stops after a short batch or `max_batches` batches. A batch must fit
the role's statement_timeout (roles.sql), or a timeout rolls back the whole batch. Logs carry step names, outcome
codes and counts only: no donation, creator or payment id.

Not here: the 0075 payout build (ledger_payout_shadow_build) is per creator and this role cannot enumerate creators;
it stays an operator action for each G5 shadow period. Stripe: W7's posting writers (migration 0083) are appended to
STEPS in a follow-up once 0083 is merged; nothing Stripe is called before then.
"""

import logging
import sys

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

log = logging.getLogger("hyperchat.ledger.poster")
ROLE = "hyperchat_ledger_poster"  # migration 0087: EXECUTE on the two pending walkers only
# (step, pending walker, the outcome codes that are postings). Stripe seam: W7's 0083 walker is appended here.
STEPS = (
    ("ledger", "SELECT public.ledger_post_pending(%s)", frozenset({"recognized", "reversed", "recognized_reversed"})),
    ("agency_commission", "SELECT public.agency_commission_post_pending(%s)",
     frozenset({"accrued", "on_hold", "reversed", "accrued_reversed", "on_hold_reversed"})),
)


def run_pass(conn: psycopg.Connection, batch: int, max_batches: int) -> dict:
    """One pass of every step on `conn` (autocommit, acting as hyperchat_ledger_poster). Returns, per step, the postings,
    the batches run and the last batch's outcome counts (refused or held donations are re-counted by every batch)."""
    if not conn.autocommit:
        raise ValueError("the poster needs an autocommit connection: one batch, one transaction")
    if conn.execute("SELECT current_user").fetchone()[0] != ROLE:  # the live session, not only the setting
        raise PermissionError(f"the poster runs only as {ROLE}")
    out = {}
    for name, sql, postings in STEPS:
        posted = batches = 0
        counts: dict = {}
        while batches < max_batches:
            counts = conn.execute(sql, (batch,)).fetchone()[0]
            batches += 1
            n = sum(v for k, v in counts.items() if k in postings)
            posted += n
            if n < batch:
                break
        out[name] = {"posted": posted, "batches": batches, "last": counts}
        log.info("ledger poster step", extra={"step": name, "posted": posted, "batches": batches, "outcomes": counts})
    return out


def run_cli(settings) -> int:
    """Exit 0 done or disabled, 1 a step failed, 2 refused to start."""
    if settings.db_user != ROLE:
        print(f"refused: HYPERCHAT_DB_USER must be {ROLE}", file=sys.stderr)
        return 2
    if not settings.ledger_poster_enabled:
        print("ledger poster: disabled (HYPERCHAT_LEDGER_POSTER_ENABLED is not true)")
        return 0
    params = conninfo_to_dict(settings.db_conninfo())
    params.pop("password", None)  # peer authentication as hyperchat_ledger_poster: no password is ever sent
    params["application_name"] = "hyperchat-ledger-poster"
    try:
        with psycopg.connect(make_conninfo(**params), autocommit=True) as conn:
            result = run_pass(conn, settings.ledger_poster_batch, settings.ledger_poster_max_batches)
    except PermissionError:
        print(f"refused: the session is not {ROLE}", file=sys.stderr)
        return 2
    except psycopg.Error as exc:  # the SQLSTATE only: a message may quote a row
        log.error("ledger poster failed", extra={"reason": exc.sqlstate or type(exc).__name__})
        return 1
    print("ledger poster: " + " ".join(f"{k}={v['posted']}" for k, v in result.items()))
    return 0


def main() -> int:
    from app.core.config import get_settings
    from app.core.logging import configure_logging
    settings = get_settings()
    configure_logging(settings.log_level)
    return run_cli(settings)


if __name__ == "__main__":
    raise SystemExit(main())
