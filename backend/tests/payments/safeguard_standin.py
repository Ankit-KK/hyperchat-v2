"""TEST-ONLY. 0123 closes payouts and agency payments until their safeguards are installed. A test of what a payout step does
once they are puts an empty list in place of ONE of the two functions, in the test database, as its owner, and puts the text
back. The other list stays closed. This is not how a safeguard arrives: its own migration takes out its entry."""

from contextlib import contextmanager

from app.payments import verify
from tests.integration import fixture_db

PAYOUT, AGENCY = "payout_safeguards_missing", "agency_payment_safeguards_missing"
MARK = "TEST-ONLY stand-in for the installed safeguards"


def pinned(function: str) -> str:
    """The fingerprint of the function's text that the newest head expects."""
    return [d["pins"][function] for d in verify.HEAD_DELTAS.values() if function in d["pins"]][-1]


def installed(function: str) -> str:
    with fixture_db() as conn:
        return conn.execute("SELECT md5(prosrc) FROM pg_proc WHERE oid = %s::regprocedure",
                            (f"public.{function}()",)).fetchone()[0]


def standin_sql(function: str, answer: str = "'{}'::text[]") -> str:
    return (f"CREATE OR REPLACE FUNCTION public.{function}() RETURNS text[] LANGUAGE sql STABLE "
            f"SET search_path = pg_catalog, pg_temp AS $$ /* {MARK} */ SELECT {answer} $$")


@contextmanager
def safeguards_present(function: str, answer: str = "'{}'::text[]"):
    assert installed(function) == pinned(function)  # never take a stand-in an interrupted run left behind for the original
    with fixture_db() as conn:
        original = conn.execute("SELECT pg_get_functiondef(%s::regprocedure)", (f"public.{function}()",)).fetchone()[0]
    try:
        with fixture_db() as conn:
            conn.execute(standin_sql(function, answer))
        yield
    finally:
        with fixture_db() as conn:
            conn.execute(original)
    assert installed(function) == pinned(function)
