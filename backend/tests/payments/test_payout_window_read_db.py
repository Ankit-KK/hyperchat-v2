"""Payout window read (migration 0141) on PostgreSQL: the window's end and whether it has passed agree with the check the
payout functions make themselves, a batch that ended has neither, the caller learns only whether they are the recorded
approver, and no payout answer carries another administrator's account id. The ids stay in the append-only records."""

import re
import secrets
import uuid
from datetime import datetime
from pathlib import Path

import psycopg
import pytest

from tests.integration import DOMAIN, acting_admin, db, fixture_db, make_user, new_browser, requires_db, signed_in
from tests.payments.safeguard_standin import PAYOUT, safeguards_present
from tests.payments.test_ledger_db import ROLES
from tests.payments.test_payout_batches_db import (B, _admin_session, _age_event, _approve, _batch, _creator, _digest,
                                                   _export, _manifested, _now, _post_with, _prepare, gate_open,  # noqa: F401
                                                   policy)  # noqa: F401
from tests.stepup import session_read_check
from tests.stepup.test_sec_a_f_db import api  # noqa: F401 (the fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
READ = "SELECT o_result, o_data FROM public.ledger_admin_payout_windows(%s, %s::bigint[])"
KEYS = {"approver_recorded", "you_are_approver", "batches"}
BATCH_KEYS = {"id", "window_ends_at", "window_has_passed"}
IDENTITIES = {"ledger_payout_batch_events": "actor_user_id", "ledger_payout_manifests": "actor_user_id",
              "ledger_payout_exports": "actor_user_id", "ledger_payout_export_deliveries": "actor_user_id",
              "ledger_payout_approval_policy": "approver_user_id"}
DOC = Path(__file__).resolve().parents[3] / "docs" / "operations" / "payout-identities.md"


# Rows for exact times: the caller rolls every one of them back.
def _row(conn, age: str) -> int:
    return conn.execute("INSERT INTO public.ledger_payout_batches (as_of, line_count, total_inr_paise, excluded_count, "
                        "line_digest, built_at) VALUES (clock_timestamp(), 0, 0, 0, repeat('0', 64), "
                        "now() - %s::interval) RETURNING id", (age,)).fetchone()[0]


def _event(conn, batch: int, event: str, age: str = "0", actor: str | None = None) -> None:
    who = None if event == "expired" else actor or str(uuid.uuid4())
    conn.execute("INSERT INTO public.ledger_payout_batch_events (batch_id, event, actor_user_id, grant_id, reason, "
                 "recorded_at) VALUES (%s, %s, %s, %s, %s, now() - %s::interval)",
                 (batch, event, who, who and str(uuid.uuid4()), "a test rejection" if event == "rejected" else None, age))


def _rule(conn, approver: str, expiry: str = "3 days", after: str = "0") -> None:
    with safeguards_present(PAYOUT):  # 0123 takes this row only once the payout safeguards are installed
        conn.execute("INSERT INTO public.ledger_payout_approval_policy (approver_user_id, batch_expiry, effective_from, "
                     "reason) VALUES (%s, %s::interval, now() + %s::interval, 'test: rolled back')",
                     (approver, expiry, after))


def _windows(conn, admin: str, *batches: int) -> dict:
    result, data = conn.execute(READ, (admin, list(batches))).fetchone()
    assert result == "ok" and set(data) == KEYS
    assert all(set(b) == BATCH_KEYS for b in data["batches"])
    return {b["id"]: (b["window_ends_at"], b["window_has_passed"]) for b in data["batches"]}


@pytest.mark.parametrize("rule", [None, "1 hour"])
@pytest.mark.parametrize("stage", ["open", "approved", "manifested"])
def test_the_window_agrees_with_the_payout_check_to_the_microsecond(stage, rule):
    admin, length = acting_admin().user.id, rule or "3 days"
    with fixture_db() as conn, conn.transaction(force_rollback=True):  # one transaction: one now()
        if rule:
            _rule(conn, str(uuid.uuid4()), rule)
        for age, passed in ((f"{length} -1 microseconds", False), (length, False), (f"{length} 1 microsecond", True)):
            batch = _row(conn, "20 days" if stage == "manifested" else age)  # the manifest starts a new window
            if stage != "open":
                _event(conn, batch, "approved")
            if stage == "manifested":
                _event(conn, batch, "manifested", age)
            ends, has_passed = _windows(conn, admin, batch)[batch]
            assert has_passed is passed, age
            assert conn.execute("SELECT %s::timestamptz = now() - %s::interval + %s::interval",
                                (ends, age, length)).fetchone()[0], age
            for step in ("export",) if stage == "manifested" else ("approve", "manifest"):
                problem = conn.execute("SELECT public.ledger_payout_batch_problem(%s, %s)", (batch, step)).fetchone()[0]
                assert (problem == "not_open") is passed, (step, age, problem)


@pytest.mark.parametrize("end", ["rejected", "expired", "exported"])
def test_a_batch_that_ended_has_no_window(end):
    admin = acting_admin().user.id
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        batch = _row(conn, "10 days")
        _event(conn, batch, "manifested", "9 days")
        assert _windows(conn, admin, batch)[batch][1] is True  # past its window, and not recorded as expired
        _event(conn, batch, end)
        assert _windows(conn, admin, batch) == {batch: (None, None)}


def test_a_passed_window_is_information_only():
    """Reading it records nothing: the batch stays open until the payout run records the expiry."""
    admin = acting_admin().user.id
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        batch = _row(conn, "10 days")
        assert _windows(conn, admin, batch)[batch][1] is True
        assert conn.execute("SELECT count(*) FROM public.ledger_payout_batch_events WHERE batch_id = %s",
                            (batch,)).fetchone()[0] == 0


def test_a_rule_counts_from_its_start_and_not_before():
    admin = acting_admin().user.id
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        batch = _row(conn, "2 hours")
        before = _windows(conn, admin, batch)
        _rule(conn, admin, "1 hour", after="1 day")  # scheduled: neither the window nor the approver yet
        data = conn.execute(READ, (admin, [batch])).fetchone()[1]
        assert (data["approver_recorded"], data["you_are_approver"]) == (False, False)
        assert _windows(conn, admin, batch) == before and before[batch][1] is False
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        batch = _row(conn, "2 hours")
        _rule(conn, admin, "1 hour")  # in force: the open batch is past its window now
        assert _windows(conn, admin, batch)[batch][1] is True


def test_the_caller_learns_only_whether_they_are_the_approver():
    old, approver, other = (acting_admin().user.id for _ in range(3))

    def answer(conn, who: str) -> tuple:
        data = conn.execute(READ, (who, [])).fetchone()[1]
        assert set(data) == KEYS and data["batches"] == []
        assert not any(administrator in str(data) for administrator in (old, approver, other))
        return data["approver_recorded"], data["you_are_approver"]
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        assert [answer(conn, who) for who in (old, approver, other)] == [(False, False)] * 3
        _rule(conn, old)
        assert [answer(conn, who) for who in (old, approver)] == [(True, True), (True, False)]
    with fixture_db() as conn, conn.transaction():  # two transactions: a later rule must start later
        _rule(conn, old)
    try:
        with fixture_db() as conn, conn.transaction(force_rollback=True):
            _rule(conn, approver)
            assert [answer(conn, who) for who in (old, approver, other)] == [(True, False), (True, True), (True, False)]
    finally:
        with fixture_db() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.ledger_payout_approval_policy DISABLE TRIGGER "
                         "ledger_payout_approval_policy_append_only")
            conn.execute("DELETE FROM public.ledger_payout_approval_policy WHERE reason = 'test: rolled back'")
            conn.execute("ALTER TABLE public.ledger_payout_approval_policy ENABLE TRIGGER "
                         "ledger_payout_approval_policy_append_only")


def test_the_limits_of_a_request():
    admin = acting_admin().user.id
    with db("hyperchat_app") as conn:
        assert _windows(conn, admin) == {}
        assert _windows(conn, admin, 999_999_999_999) == {}  # unknown: left out
        assert conn.execute(READ, (admin, list(range(10**12, 10**12 + 100)))).fetchone()[0] == "ok"
        for bad in (None, list(range(101))):
            assert conn.execute(READ, (admin, bad)).fetchone() == ("bad_request", None)
        for nobody in (None, str(uuid.uuid4()), make_user(f"window-{secrets.token_hex(4)}{DOMAIN}")):
            assert conn.execute(READ, (nobody, [])).fetchone() == ("not_authorized", None)


@pytest.mark.parametrize("case", session_read_check.CASES)
def test_the_read_checks_the_session_as_it_is_now(case):
    session_read_check.CASES[case](lambda conn, who: conn.execute(READ, (who, [])).fetchone()[0])


def test_only_the_api_role_runs_it_and_nobody_gained_a_right_on_the_records():
    with fixture_db() as conn:
        for role in ROLES:  # PUBLIC included
            assert conn.execute("SELECT has_function_privilege(%s, 'public.ledger_admin_payout_windows(uuid, bigint[])', "
                                "'EXECUTE')", (role,)).fetchone()[0] is (role == "hyperchat_app"), role
            for table in IDENTITIES:
                assert not conn.execute("SELECT has_table_privilege(%s, %s, 'INSERT, UPDATE, DELETE, TRUNCATE')",
                                        (role, f"public.{table}")).fetchone()[0], (role, table)
                assert not conn.execute("SELECT has_any_column_privilege(%s, %s, 'INSERT, UPDATE')",
                                        (role, f"public.{table}")).fetchone()[0], (role, table)
    with db("hyperchat_app") as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("SELECT 1 FROM public.ledger_payout_approval_policy")


# ── the API: no other administrator's id, and the records keep it ──

def _answers(browser, headers, batch: int) -> list:
    return [browser.get(path, headers=headers) for path in (B, f"{B}/{batch}", f"{B}/{batch}/manifest")]


def test_no_payout_answer_carries_another_administrators_account_id(api, policy):  # noqa: F811
    """Every answer an ordinary administrator can get, refusals included, before and after each step."""
    batch = _batch(_creator()[0])
    a, ha, auth_a, owner = _admin_session(api, "payw-a")
    b, hb, auth_b, other = _admin_session(api, "payw-b")
    policy(owner)
    seen = {owner: _answers(a, ha, batch), other: _answers(b, hb, batch)}  # by who received them
    seen[other].append(_approve(b, hb, auth_b, batch, _digest(batch)))  # refused: not_owner
    seen[owner].append(_approve(a, ha, auth_a, batch, _digest(batch)))
    seen[other] += [*_answers(b, hb, batch), _post_with(b, hb, auth_b, "payout.manifest.export", batch, {}, "manifest", None),
                    *_answers(b, hb, batch), _export(b, hb, auth_b, batch)]  # refused: not_owner
    seen[owner].append(_export(a, ha, auth_a, batch))
    reason = "a rejection after the export"
    seen[other].append(_post_with(b, hb, auth_b, "payout.batch.reject", batch, {"reason": reason}, "reject",
                                  {"reason": reason}))
    seen[owner] += _answers(a, ha, batch)
    seen[other] += _answers(b, hb, batch)
    for receiver, hidden in ((owner, other), (other, owner)):
        for r in seen[receiver]:
            for form in (hidden, hidden.replace("-", "")):
                assert form not in r.text and form not in str(r.headers), (r.request.method, r.request.url)
    listed, detail = a.get(B, headers=ha).json(), a.get(f"{B}/{batch}", headers=ha).json()
    assert [(e["event"], e["actor"]) for e in detail["events"]] == [
        ("approved", "you"), ("manifested", "another administrator"), ("exported", "you")]
    assert set(detail["events"][0]) == {"event", "actor", "reason", "recorded_at"}
    assert [e["actor"] for e in b.get(f"{B}/{batch}", headers=hb).json()["events"]] == [
        "another administrator", "you", "another administrator"]
    assert (listed["approver_recorded"], listed["you_are_approver"]) == (True, True)
    assert (detail["approver_recorded"], detail["you_are_approver"]) == (True, True)
    assert b.get(B, headers=hb).json()["you_are_approver"] is False
    assert (detail["batch"]["window_ends_at"], detail["batch"]["window_has_passed"]) == (None, None)

    # the records: complete, readable by the operator's documented query, and closed to the API's role
    query = re.search(r"```sql\n(.*?)```", DOC.read_text(encoding="utf-8"), re.S)[1].replace(":batch", str(batch))
    with db("hyperchat_readonly") as conn:
        rows = [(r[0], r[1], str(r[2])) for r in conn.execute(query)]
    assert sorted(rows) == sorted([("event", "approved", owner), ("event", "manifested", other), ("event", "exported", owner),
                                   ("manifest", "manifested", other), ("export", "exported", owner),
                                   ("delivery", "delivery 1", owner)])
    with db("hyperchat_app") as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(query)
    for table, column in IDENTITIES.items():  # not even the tables' owner alters or removes one
        for sql in (f"UPDATE public.{table} SET {column} = gen_random_uuid()", f"DELETE FROM public.{table}"):
            with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
                conn.execute(sql)


def test_a_passed_window_and_a_recorded_expiry_are_two_things(api, policy):  # noqa: F811
    a, ha, auth, _, _, batch = _manifested(api, policy, "payw-x")
    before = a.get(f"{B}/{batch}", headers=ha).json()["batch"]
    assert before["window_has_passed"] is False and datetime.fromisoformat(before["window_ends_at"]) > _now()
    _age_event(batch, "manifested", "4 days")
    passed = a.get(f"{B}/{batch}", headers=ha).json()["batch"]
    assert (passed["window_has_passed"], passed["closed_as"]) == (True, "manifested")
    assert _export(a, ha, auth, batch).json()["code"] == "not_open"  # the step decides for itself
    assert _prepare(_now())[0] >= 1
    detail = a.get(f"{B}/{batch}", headers=ha).json()
    assert (detail["batch"]["window_has_passed"], detail["batch"]["closed_as"]) == (None, "expired")
    assert (detail["events"][-1]["event"], detail["events"][-1]["actor"]) == ("expired", None)  # nobody acted
    assert detail["batch"] in a.get(B, headers=ha).json()["batches"]


@pytest.mark.parametrize("change", ["is_active = false", "role = 'user'", None])
def test_a_record_keeps_its_administrator_when_the_account_is_disabled_demoted_or_deleted(change):
    gone, reader = make_user(f"window-{secrets.token_hex(4)}{DOMAIN}", role="admin", legal=False), acting_admin().user.id
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        batch = _row(conn, "0")
        _event(conn, batch, "approved", actor=gone)
        sql = f"UPDATE public.users SET {change} WHERE id = %s" if change else "DELETE FROM public.users WHERE id = %s"
        assert conn.execute(sql, (gone,)).rowcount == 1
        assert conn.execute("SELECT actor_user_id::text FROM public.ledger_payout_batch_events WHERE batch_id = %s",
                            (batch,)).fetchall() == [(gone,)]
        assert batch in _windows(conn, reader, batch)


def test_the_payout_pages_stay_closed_to_everyone_else(app):
    creator, anonymous = new_browser(app), new_browser(app)
    signed_in(creator, "window-creator" + DOMAIN)
    for path in (B, f"{B}/1"):
        assert (creator.get(path).status_code, anonymous.get(path).status_code) == (403, 401), path
