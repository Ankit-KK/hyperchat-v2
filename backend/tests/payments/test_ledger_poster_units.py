"""The ledger poster's pass logic without a database: order, bounds, the role gates and the off switch."""

from types import SimpleNamespace

import psycopg
import pytest

from app.ledger import hold_history, poster


class FakeConn:
    def __init__(self, user="hyperchat_ledger_poster", replies=None, autocommit=True):
        self.autocommit, self.user, self.calls = autocommit, user, []
        self.replies = {k: list(v) for k, v in (replies or {}).items()}

    def execute(self, sql, args=None):
        self.calls.append((sql, args))
        if sql == "SELECT current_user":
            row = (self.user,)
        else:
            queue = self.replies.get(sql, [])
            row = (queue.pop(0) if queue else {},)
        return SimpleNamespace(fetchone=lambda: row)


LEDGER_SQL, COMMISSION_SQL = (s for _, s, _ in poster.STEPS)


def test_ledger_runs_before_commission_and_a_short_batch_ends_a_step():
    conn = FakeConn(replies={LEDGER_SQL: [{"recognized": 2, "reversed": 1, "refused_rule_bounds": 4}],
                             COMMISSION_SQL: [{"on_hold": 1, "held": 3}]})
    out = poster.run_pass(conn, batch=5, max_batches=10)
    assert [c[0] for c in conn.calls] == ["SELECT current_user", LEDGER_SQL, COMMISSION_SQL]
    assert out["ledger"] == {"posted": 3, "batches": 1, "last": {"recognized": 2, "reversed": 1,
                                                                    "refused_rule_bounds": 4}}
    assert out["agency_commission"]["posted"] == 1


def test_full_batches_continue_until_the_cap():
    conn = FakeConn(replies={LEDGER_SQL: [{"recognized": 2}] * 5})
    out = poster.run_pass(conn, batch=2, max_batches=3)
    assert out["ledger"] == {"posted": 6, "batches": 3, "last": {"recognized": 2}}
    assert all(args == (2,) for sql, args in conn.calls if sql == LEDGER_SQL)


def test_only_skips_and_refusals_never_loop():  # refused/held donations are recounted by every batch: not progress
    conn = FakeConn(replies={LEDGER_SQL: [{"held": 50, "refused_rule_bounds": 50}] * 5})
    assert poster.run_pass(conn, batch=1, max_batches=10)["ledger"]["batches"] == 1


@pytest.mark.parametrize("conn", [FakeConn(user="hyperchat_app"), FakeConn(autocommit=False)])
def test_any_other_session_is_refused_before_a_writer_runs(conn):
    with pytest.raises((PermissionError, ValueError)):
        poster.run_pass(conn, batch=1, max_batches=1)
    assert all(sql == "SELECT current_user" for sql, _ in conn.calls)


def _settings(**kw):
    base = dict(db_user="hyperchat_ledger_poster", ledger_poster_enabled=True, ledger_poster_batch=1,
                ledger_poster_max_batches=1, ledger_poster_stripe_enabled=False)
    return SimpleNamespace(**{**base, **kw})


def test_run_cli_refuses_another_role(monkeypatch):
    monkeypatch.setattr(poster.psycopg, "connect", lambda *a, **k: pytest.fail("connected"))
    assert poster.run_cli(_settings(db_user="hyperchat_app")) == 2


def test_run_cli_is_off_by_default(monkeypatch, capsys):
    from app.core.config import Settings
    assert Settings.model_fields["ledger_poster_enabled"].default is False
    monkeypatch.setattr(poster.psycopg, "connect", lambda *a, **k: pytest.fail("connected"))
    assert poster.run_cli(_settings(ledger_poster_enabled=False)) == 0
    assert "disabled" in capsys.readouterr().out


# ── M-LB1 (0096) gate 2: the Stripe step exists only when ledger_poster_stripe_enabled is true ──
STRIPE_SQL = poster.STRIPE_STEP[1]


def test_without_the_setting_no_stripe_sql_is_issued_at_all():
    conn = FakeConn(replies={STRIPE_SQL: [{"recognized": 9}]})
    out = poster.run_pass(conn, batch=5, max_batches=10)
    assert "stripe" not in out and all("stripe" not in sql for sql, _ in conn.calls)


def test_the_stripe_step_calls_only_the_gated_walker_between_the_ledger_and_commission():
    conn = FakeConn(replies={STRIPE_SQL: [{"recognized": 2, "refused_fx_unverified": 1}]})
    out = poster.run_pass(conn, batch=5, max_batches=10, stripe=True)
    assert [c[0] for c in conn.calls] == ["SELECT current_user", LEDGER_SQL, STRIPE_SQL, COMMISSION_SQL]
    assert STRIPE_SQL == "SELECT public.ledger_post_stripe_pending_gated(%s)"
    assert out["stripe"]["posted"] == 2


def test_with_the_database_switch_off_the_stripe_step_posts_nothing_and_never_loops(caplog):
    conn = FakeConn(replies={STRIPE_SQL: [{"disabled": 0}] * 5})
    with caplog.at_level("INFO", logger="hyperchat.ledger.poster"):
        out = poster.run_pass(conn, batch=1, max_batches=10, stripe=True)
    assert out["stripe"] == {"posted": 0, "batches": 1, "last": {"disabled": 0}}
    assert any(getattr(r, "step", None) == "stripe" and r.outcomes == {"disabled": 0} for r in caplog.records)


@pytest.mark.parametrize("enabled", [False, True])
def test_run_cli_passes_the_setting_through(monkeypatch, enabled):
    from app.core.config import Settings
    assert Settings.model_fields["ledger_poster_stripe_enabled"].default is False
    seen = {}

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(poster.psycopg, "connect", lambda *a, **k: Conn())
    def run_pass(conn, batch, max_batches, stripe=False):
        seen["stripe"] = stripe
        return {}

    monkeypatch.setattr(poster, "run_pass", run_pass)
    settings = _settings(ledger_poster_stripe_enabled=enabled, db_conninfo=lambda: "host=localhost dbname=x")
    assert poster.run_cli(settings) == 0
    assert seen["stripe"] is enabled


# ── 0145: the history of the evidence hold could not be recorded ──

class Session:
    """A connection as psycopg's context manager; `error` is what its first statement raises."""

    def __init__(self, error=None):
        self.error, self.calls, self.autocommit = error, [], True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=None):
        self.calls.append(sql)
        if self.error:
            raise self.error


def _error(cls, state=None):
    exc = cls("a row's values")
    if state:
        exc.sqlstate = state
    return exc


def _run(monkeypatch, *sessions):
    """run_cli over these connections in turn: (exit code, how many it opened, the connection strings)."""
    left, opened = list(sessions), []

    def connect(conninfo, **kw):
        opened.append((conninfo, kw))
        session = left.pop(0)
        if isinstance(session, Exception):
            raise session
        return session

    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr(hold_history.time, "sleep", lambda s: None)
    code = poster.run_cli(_settings(db_conninfo=lambda: "host=localhost dbname=x password=secret"))
    assert not left
    return code, opened


def _logged(caplog):
    return [(r.name, r.levelname, r.getMessage(), r.reason) for r in caplog.records]


@pytest.mark.parametrize("error, reason", [
    (_error(psycopg.OperationalError), "OperationalError"), (_error(psycopg.InterfaceError), "InterfaceError"),
    (_error(psycopg.errors.InsufficientPrivilege), "42501"), (_error(psycopg.errors.QueryCanceled), "57014"),
    (_error(psycopg.errors.SerializationFailure), "40001"), (_error(psycopg.errors.CheckViolation), "23514"),
    (_error(psycopg.DatabaseError, "HH144"), "HH144")])
@pytest.mark.parametrize("at", ["connecting", "in a statement"])
def test_every_other_database_error_ends_as_before_and_calls_nothing(monkeypatch, caplog, capsys, error, reason, at):
    session = error if at == "connecting" else Session(error)
    code, opened = _run(monkeypatch, session)
    assert code == 1 and len(opened) == 1 and capsys.readouterr() == ("", "")
    assert _logged(caplog) == [("hyperchat.ledger.poster", "ERROR", "ledger poster failed", reason)]


def test_a_history_that_was_not_recorded_is_alerted_from_a_new_connection(monkeypatch, caplog, capsys):
    failed, fresh = Session(_error(psycopg.DatabaseError, "HH145")), Session()
    code, opened = _run(monkeypatch, failed, fresh)
    assert code == 1 and opened[0] == opened[1] and "secret" not in opened[1][0] and opened[1][1] == {"autocommit": True}
    assert failed.calls == ["SELECT current_user"] and fresh.calls == ["SELECT public.ledger_fx_hold_alert()"]
    assert capsys.readouterr() == ("", "")
    assert _logged(caplog) == [("hyperchat.ledger.poster", "ERROR", "ledger poster failed", "HH145")]


def test_an_alert_that_cannot_be_written_is_logged_and_the_pass_still_fails(monkeypatch, caplog):
    code, opened = _run(monkeypatch, Session(_error(psycopg.DatabaseError, "HH145")),
                        *[_error(psycopg.OperationalError)] * 3)
    assert code == 1 and len(opened) == 4
    assert _logged(caplog) == [
        ("hyperchat.ledger.poster", "ERROR", "ledger poster failed", "HH145"),
        ("hyperchat.ledger.hold_history", "ERROR", "hold history alert not written", "OperationalError")]
