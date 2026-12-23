"""TEST-ONLY. 0122 answers "is this bank receipt verified?" with NO for every receipt, and nothing in the product changes
that yet. A test of what happens AFTER a verification replaces that one function in the test database, as its owner, and
puts the text back. This is not the mechanism and proves nothing about it: the migration that brings the real verified
record must prove with that record that it is recognised.

Import the fixture and name it in `pytestmark` or in the test. Its value changes the answer for the same test:
`test_only_receipts_count_as_verified("p_receipt = 7")`."""

import pytest

from app.payments import verify
from tests.integration import fixture_db

FUNCTION = "ledger_settlement_receipt_verified"
MARK = "TEST-ONLY stand-in for a verified bank receipt"


def pinned() -> str:
    """The fingerprint of the function's text that the newest head expects."""
    return [d["pins"][FUNCTION] for d in verify.HEAD_DELTAS.values() if FUNCTION in d["pins"]][-1]


def installed() -> str:
    with fixture_db() as conn:
        return conn.execute("SELECT md5(prosrc) FROM pg_proc WHERE oid = %s::regprocedure",
                            (f"public.{FUNCTION}(bigint)",)).fetchone()[0]


def standin_sql(answer: str) -> str:
    return (f"CREATE OR REPLACE FUNCTION public.{FUNCTION}(p_receipt bigint) RETURNS boolean LANGUAGE sql STABLE "
            f"SET search_path = pg_catalog, pg_temp AS $$ /* {MARK} */ SELECT {answer} $$")


@pytest.fixture
def test_only_receipts_count_as_verified():
    assert installed() == pinned()  # never take a stand-in that an interrupted run left behind for the original
    with fixture_db() as conn:
        original = conn.execute("SELECT pg_get_functiondef(%s::regprocedure)",
                                (f"public.{FUNCTION}(bigint)",)).fetchone()[0]

    def answers(sql: str) -> None:
        with fixture_db() as conn:
            conn.execute(standin_sql(sql))

    try:
        answers("true")
        yield answers
    finally:
        with fixture_db() as conn:
            conn.execute(original)
    assert installed() == pinned()
