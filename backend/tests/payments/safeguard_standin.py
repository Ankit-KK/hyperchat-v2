"""TEST-ONLY. 0123 closes payouts and agency payments until their safeguards are installed. A test of what a payout step does
once they are puts an empty list in place of ONE of the two functions, in the test database, as its owner, and puts the text
back. The other list stays closed. This is not how a safeguard arrives: its own migration takes out its entry."""

from contextlib import contextmanager, nullcontext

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
def restore_confirmed():
    """TEST-ONLY. 0125: the recorded owner's confirmation of this database as it is stored, without its passkey (the owner
    guard is off for this one row); what the passkey needs is tested in test_creator_reserves_db.py."""
    table = "public.ledger_payout_restore_confirmations"
    with fixture_db() as conn, conn.transaction():
        conn.execute(f"ALTER TABLE {table} DISABLE TRIGGER ledger_payout_restore_confirmations_owner_guard")
        row, = conn.execute(
            f"INSERT INTO {table} (database_identity, fingerprint_sha256, reserve_steps, adjustments, exports, exported_voids, "
            "reason, evidence_ref, evidence_sha256, actor_user_id, grant_id) "
            "SELECT public.transcription_database(), repeat('0', 64), 0, 0, 0, 0, %s, "
            "'test', repeat('0', 64), gen_random_uuid(), gen_random_uuid() RETURNING id", (MARK,)).fetchone()
        conn.execute(f"ALTER TABLE {table} ENABLE TRIGGER ledger_payout_restore_confirmations_owner_guard")
    try:
        yield
    finally:
        with fixture_db() as conn, conn.transaction():
            conn.execute(f"ALTER TABLE {table} DISABLE TRIGGER ledger_payout_restore_confirmations_append_only")
            conn.execute(f"DELETE FROM {table} WHERE id = %s", (row,))
            conn.execute(f"ALTER TABLE {table} ENABLE TRIGGER ledger_payout_restore_confirmations_append_only")


@contextmanager
def safeguards_present(function: str, answer: str = "'{}'::text[]", *, confirmed: bool = True):
    """`confirmed` (creator payouts only): 0125's confirmation is stored as well."""
    with restore_confirmed() if confirmed and function == PAYOUT else nullcontext():
        with _replaced(function, answer):
            yield


@contextmanager
def _replaced(function: str, answer: str):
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
