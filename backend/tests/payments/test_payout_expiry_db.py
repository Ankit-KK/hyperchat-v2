"""Payout expiry on its own (migration 0142) on PostgreSQL: with every gate closed it records 'expired' for the overdue
batches and writes nothing else. The amounts stay held until the next run with an open gate, which gives each back once."""

import re
from io import StringIO
from pathlib import Path

import psycopg
import pytest

from app.payments.payouts import expire, main, walk
from tests.integration import db, fixture_db, requires_db
from tests.payments.test_ledger_db import LEDGER, as_role
from tests.payments.test_ledger_payout_db import _admin, _build, _now
from tests.payments.test_payout_batches_db import (_age_event, _batch, _close, _creator, _post_with, _prepare,  # noqa: F401
                                                   _voided, gate_open, policy)  # noqa: F401
from tests.payments.test_payout_fence_db import _Run, _stage_for_reject, _staged, _waiting
from tests.payments.test_payout_window_read_db import _event, _row, _rule
from tests.payments.test_reversals_b_db import _monitor_ran
from tests.stepup.test_sec_a_f_db import api  # noqa: F401 (the fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
EXPIRE = "SELECT public.ledger_payout_expire_batches()"
# everything an expiry must leave alone; the events table is the only one it writes
UNTOUCHED = ("ledger_payout_batches", "ledger_payout_batch_lines", "ledger_payout_instructions",
             "ledger_payout_instruction_voids", "ledger_payout_instruction_donations", "ledger_payout_manifests",
             "ledger_payout_exports", "ledger_payout_export_deliveries", "ledger_payout_approval_policy",
             "ledger_payout_rules", "ledger_entries", "ledger_adjustments", "ledger_held_moves", "kyc_payout_holds",
             "payment_payout_clearances", "payment_monitor_runs", "payment_reversal_monitor_runs", "stepup_grants")
DOC = Path(__file__).resolve().parents[3] / "docs" / "operations" / "payout-expiry.md"


def _overdue(batch: int, age: str = "4 days") -> None:
    with fixture_db() as conn, conn.transaction():  # test only: the table is append-only for every role
        conn.execute("ALTER TABLE public.ledger_payout_batches DISABLE TRIGGER ledger_payout_batches_append_only")
        conn.execute("UPDATE public.ledger_payout_batches SET built_at = now() - %s::interval WHERE id = %s", (age, batch))
        conn.execute("ALTER TABLE public.ledger_payout_batches ENABLE TRIGGER ledger_payout_batches_append_only")


def _expire() -> int:
    with as_role(LEDGER) as conn:
        return conn.execute(EXPIRE).fetchone()[0]


def _ends(batch: int) -> list[str]:
    with fixture_db() as conn:
        return [r[0] for r in conn.execute("SELECT event FROM public.ledger_payout_batch_events WHERE batch_id = %s "
                                           "ORDER BY id", (batch,))]


def _contents() -> dict:
    with fixture_db() as conn:
        return {t: conn.execute(f"SELECT count(*), md5(string_agg(t::text, '|' ORDER BY t::text)) FROM public.{t} t"
                                ).fetchone() for t in UNTOUCHED}


def _balance(sid: str) -> tuple:
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT * FROM public.ledger_payout_figures(%s, now())", (sid,)).fetchone()


def _documented(number: int) -> list[tuple]:
    """The runbook's own query (0: the overdue batches, 1: the amounts still held), as its role."""
    with db("hyperchat_readonly") as conn:
        return conn.execute(re.findall(r"```sql\n(.*?)```", DOC.read_text(encoding="utf-8"), re.S)[number]).fetchall()


def test_with_closed_gates_it_records_the_expiry_and_the_amount_waits_for_the_next_run():
    sid, _ = _creator()
    batch = _batch(sid)
    _overdue(batch)
    _monitor_ran(ok=False)  # closed for every provider
    with as_role(LEDGER) as conn:
        assert walk(conn, _now(), out=StringIO()) == 2
    assert _ends(batch) == []  # the gap: the run writes nothing while every gate is closed
    overdue = _documented(0)
    assert batch in [r[0] for r in overdue]
    contents, balance = _contents(), _balance(sid)

    out = StringIO()
    with as_role(LEDGER) as conn:
        assert expire(conn, out=out) == 0
    assert out.getvalue().startswith(f"recorded: {len(overdue)} batch(es) expired")
    with fixture_db() as conn:
        assert conn.execute("SELECT event, actor_user_id, grant_id, reason FROM public.ledger_payout_batch_events "
                            "WHERE batch_id = %s", (batch,)).fetchall() == [("expired", None, None, None)]
    assert _contents() == contents and _balance(sid) == balance  # nothing else moved, the balance included
    assert _documented(0) == [] and (batch, 1, 8900) in _documented(1)
    assert _expire() == 0 and _ends(batch) == ["expired"]  # repeating it finds nothing
    assert _close(_now())[0] == "payout_gate_closed"  # no gate was opened

    _monitor_ran()  # a gate opens again
    assert _build(sid)[0] == "nothing_payable"  # still held: it cannot be paid a second time meanwhile
    _prepare(_now())
    assert _voided(sid) == 1 and batch not in [r[0] for r in _documented(1)]
    voids = _contents()["ledger_payout_instruction_voids"]
    _prepare(_now())
    assert _contents()["ledger_payout_instruction_voids"] == voids  # given back once
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    result, again = _close(as_of)
    assert result == "closed" and again != batch
    with fixture_db() as conn:
        assert conn.execute("SELECT amount_inr_paise FROM public.ledger_payout_batch_lines WHERE batch_id = %s "
                            "AND streamer_id = %s", (again, sid)).fetchall() == [(8900,)]  # the same amount, once
    assert _build(sid)[0] == "nothing_payable"


def test_with_an_open_gate_the_run_records_and_gives_back_in_one_step_as_before():
    sid, _ = _creator()
    batch = _batch(sid)
    _overdue(batch)
    assert _prepare(_now())[0] >= 1
    assert _ends(batch) == ["expired"] and _voided(sid) == 1
    with fixture_db() as conn:
        assert conn.execute("SELECT v.reason FROM public.ledger_payout_instruction_voids v JOIN "
                            "public.ledger_payout_batch_lines l ON l.instruction_id = v.instruction_id WHERE l.batch_id = %s",
                            (batch,)).fetchall() == [(f"payout batch {batch} expired before it was exported",)]


@pytest.mark.parametrize("rule", [None, "1 hour"])
def test_only_a_batch_past_its_recorded_window_expires(rule):
    length = rule or "3 days"
    with fixture_db() as conn, conn.transaction(force_rollback=True):  # one transaction: one now()
        if rule:
            _rule(conn, _admin(), rule)
        ages = {"inside": f"{length} -1 microseconds", "at the end": length, "past": f"{length} 1 microsecond"}
        batches = {(stage, when): _row(conn, age if stage != "manifested" else "20 days")
                   for stage in ("open", "approved", "manifested") for when, age in ages.items()}
        for (stage, when), batch in batches.items():
            if stage != "open":
                _event(conn, batch, "approved", "19 days")
            if stage == "manifested":
                _event(conn, batch, "manifested", ages[when])
        ended = {}
        for end in ("rejected", "expired", "exported"):  # however old
            ended[end] = _row(conn, "30 days")
            _event(conn, ended[end], end, "20 days")
        conn.execute(EXPIRE)

        def has_expired(batch: int) -> int:
            return conn.execute("SELECT count(*) FROM public.ledger_payout_batch_events WHERE batch_id = %s "
                                "AND event = 'expired'", (batch,)).fetchone()[0]
        assert {k: has_expired(b) for k, b in batches.items()} == {k: int(k[1] == "past") for k in batches}
        assert {k: has_expired(b) for k, b in ended.items()} == {"rejected": 0, "expired": 1, "exported": 0}


# ── at the same time as another payout action ──

@pytest.mark.parametrize("event, after", [("approved", ["approved", "expired"]), ("rejected", ["rejected"]),
                                          ("manifested", ["manifested"]), ("exported", ["exported"])])
def test_the_other_action_commits_first_and_the_waiting_expiry_sees_it(event, after):
    """An approval ends nothing; a manifest starts a new window; a rejected or exported batch is never expired."""
    batch = _batch(_creator()[0])
    _overdue(batch)
    with fixture_db() as other:
        other.execute("BEGIN")
        other.execute("SELECT public.ledger_payout_lock()")
        _event(other, batch, event)
        expiry = _Run(_expire)
        assert _waiting(), "the expiry did not wait for the payout action"
        other.execute("COMMIT")
    expiry.value()
    assert _ends(batch) == after


@pytest.mark.parametrize("stage", ["approve", "manifest", "export", "reject"])
def test_the_expiry_commits_first_and_the_waiting_action_refuses(api, policy, stage):  # noqa: F811
    """The batch is inside its window for the waiting action itself, so only the recorded expiry can refuse it."""
    if stage == "reject":
        (a, ha, auth, _), sid, batch = _stage_for_reject(api, policy, "approved", "expiry-reject")
        why = {"reason": "the owner rejects it too late"}

        def step():
            return _post_with(a, ha, auth, "payout.batch.reject", batch, why, "reject", why)
    else:
        step, sid, batch = _staged(api, policy, stage, f"expiry-{stage}")
    before = _ends(batch)
    with fixture_db() as expiry:
        expiry.execute("BEGIN")
        expiry.execute("SELECT public.ledger_payout_lock()")
        _event(expiry, batch, "expired")
        action = _Run(step)
        assert _waiting(), "the payout action did not wait for the expiry"
        expiry.execute("COMMIT")
    r = action.value()
    assert r.status_code == 409 and r.json()["code"] == "not_open", r.text
    assert _ends(batch) == [*before, "expired"] and _voided(sid) == 0


def test_two_expiries_at_once_record_one_event():
    batch = _batch(_creator()[0])
    _overdue(batch)
    with as_role(LEDGER) as first:
        first.execute("BEGIN")
        assert first.execute(EXPIRE).fetchone()[0] >= 1
        second = _Run(_expire)
        assert _waiting(), "the second expiry did not wait for the first"
        first.execute("COMMIT")
    assert second.value() == 0 and _ends(batch) == ["expired"]


def test_a_manifested_batch_expired_alone_is_given_back_by_the_next_run(api, policy):  # noqa: F811
    step, sid, batch = _staged(api, policy, "export", "expiry-m")
    _age_event(batch, "manifested", "4 days")
    assert _expire() >= 1 and _voided(sid) == 0
    assert step().json()["code"] == "not_open"
    _prepare(_now())
    assert _voided(sid) == 1 and _ends(batch) == ["approved", "manifested", "expired"]


# ── refusals, rights and what its text may do ──

def test_a_busy_lock_or_another_isolation_level_refuses_and_writes_nothing():
    batch = _batch(_creator()[0])
    _overdue(batch)
    for level in ("REPEATABLE READ", "SERIALIZABLE"):
        with as_role(LEDGER) as conn:
            conn.execute(f"BEGIN ISOLATION LEVEL {level}")
            with pytest.raises(psycopg.errors.InvalidTransactionState, match="READ COMMITTED"):
                conn.execute(EXPIRE)
            conn.execute("ROLLBACK")
    out = StringIO()
    with fixture_db() as holder, as_role(LEDGER) as conn:
        holder.execute("BEGIN")
        holder.execute("SELECT public.ledger_payout_lock()")
        conn.execute("SET lock_timeout = '200ms'")
        assert expire(conn, out=out) == 2
        holder.execute("ROLLBACK")
    assert out.getvalue().startswith("refused: another payout action") and _ends(batch) == []


def test_the_command_needs_a_login_and_takes_no_batch(monkeypatch):
    monkeypatch.delenv("HYPERCHAT_LEDGER_DSN", raising=False)
    assert main(["expire"]) == 2
    with pytest.raises(SystemExit):
        main(["expire", "1"])


def test_its_text_writes_one_word_into_one_table_and_reads_no_gate():
    with fixture_db() as conn:
        body, args = conn.execute("SELECT prosrc, pronargs FROM pg_proc WHERE oid = "
                                  "'public.ledger_payout_expire_batches()'::regprocedure").fetchone()
    assert args == 0
    assert re.findall(r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|TRUNCATE|EXECUTE|CALL)\b\s*(\S*)", body, re.I) == [
        "public.ledger_payout_batch_events"]
    assert re.findall(r"SELECT b\.id, '(\w+)'", body) == ["expired"]
    assert set(re.findall(r"public\.(\w+)", body)) == {"ledger_payout_lock", "ledger_payout_batches",
                                                      "ledger_payout_batch_events", "ledger_payout_approval_policy"}
