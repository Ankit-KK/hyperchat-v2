"""The ledger poster's pass logic without a database: order, bounds, the role gates and the off switch."""

from types import SimpleNamespace

import pytest

from app.ledger import poster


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
                ledger_poster_max_batches=1)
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
