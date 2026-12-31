"""python -m app.payments.payouts: the command starts only when the function it needs is installed."""

import pytest

from app.payments import payouts


class _Conn:
    def __init__(self, missing: bool):
        self.missing, self.asked = missing, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.asked.append((sql, params))
        return self

    def fetchone(self):
        return (self.missing,)


@pytest.mark.parametrize("missing", [True, False])
def test_the_command_starts_only_with_the_function_it_needs(missing, monkeypatch, capsys):
    conn, walked = _Conn(missing), []
    monkeypatch.setenv(payouts.DSN_ENV, "test")
    monkeypatch.setattr(payouts.psycopg, "connect", lambda *a, **k: conn)
    monkeypatch.setattr(payouts, "walk", lambda *a: walked.append(a) or 0)
    code = payouts.main(["walk", "--as-of", "2026-12-31T18:30:00Z"])
    assert conn.asked == [("SELECT to_regprocedure(%s) IS NULL", ("public.ledger_payout_restore_confirmed()",))]
    assert (code, len(walked)) == ((2, 0) if missing else (0, 1))
    assert ("refused" in capsys.readouterr().err) is missing
