"""Creator fee hardening (migration 0102) on PostgreSQL: the database itself refuses a fee change without the acting
administrator's own passkey grant for exactly this creator, fee, start and reason, while step-up enforcement is draft
too; a grant is spent once, also by two callers at the same time; a start is at most 366 days ahead; the rate history
is for active administrators only; and nothing calculated before the migration changes. Real ceremonies (a software
authenticator), synthetic accounts."""

import importlib.util
import threading
import uuid
from datetime import UTC, timedelta
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from tests.integration import DOMAIN, db, fixture_db, make_user, new_browser, requires_db, signed_in
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_db import SET_RATE, _admin, _entries, _paid_in, _post, _rate_set, _refund, fee_params
from tests.stepup.test_stepup_db import approver, grant, spend

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
REASON = "test: an approved fee change"
HISTORY = "SELECT o_result, o_data FROM public.ledger_admin_creator_rates(%s, %s, %s, %s)"
REFUSED = psycopg.errors.InsufficientPrivilege


def _minted(actor: str, sid: str, fee: int = 1000, at=None, reason: str = REASON) -> dict:
    v, session, auth = approver(actor)
    return grant(v, actor, session, auth, {"action": "creator.fee_rate.set", "target": f"creator:{sid}",
                                           "params": fee_params(fee, at, reason)})


def _in(days: float):
    with fixture_db() as conn:
        return conn.execute("SELECT now() + make_interval(secs => %s)", (days * 86400,)).fetchone()[0]


def _rows(sid: str) -> list:
    with fixture_db() as conn:
        return [r[0] for r in conn.execute("SELECT to_jsonb(r) FROM public.ledger_creator_rates r "
                                           "WHERE r.streamer_id = %s ORDER BY r.id", (sid,))]


# ── the grant ───────────────────────────────────────────────────────────────────

def test_draft_enforcement_refuses_a_fee_change_without_a_grant():
    sid, admin = _creator(), _admin()
    with fixture_db() as conn:
        assert conn.execute("SELECT state FROM public.stepup_enforcement").fetchone()[0] == "draft"
    assert _rate_set(sid, 1000, admin, approved=False) == ("step_up_required", None)
    assert _rows(sid) == []


@pytest.mark.parametrize("differs", ["nothing", "creator", "fee", "start", "start_by_a_microsecond", "start_is_now",
                                     "reason"])
def test_a_grant_is_for_exactly_this_creator_fee_start_and_reason(differs):
    """Each case approves a change that differs from the one made in that single value."""
    sid, admin, at = _creator(), _admin(), _in(2)
    approved = {"sid": sid, "fee": 1000, "at": at, "reason": REASON}
    approved |= {"nothing": {}, "creator": {"sid": _creator()}, "fee": {"fee": 999},
                 "start": {"at": at + timedelta(days=1)},
                 "start_by_a_microsecond": {"at": at + timedelta(microseconds=1)},
                 "start_is_now": {"at": None}, "reason": {"reason": REASON + "!"}}[differs]
    g = _minted(admin, **approved)
    with db() as conn:
        if differs == "nothing":
            with conn.transaction():
                assert spend(conn, admin, g) == "ok"
                assert conn.execute(SET_RATE, (sid, 1000, at, REASON, admin)).fetchone()[0] == "set"
        else:
            with pytest.raises(REFUSED, match="needs its own"), conn.transaction():
                assert spend(conn, admin, g) == "ok"
                conn.execute(SET_RATE, (sid, 1000, at, REASON, admin))
    assert [r["stepup_grant_id"] for r in _rows(sid)] == ([g["grant_id"]] if differs == "nothing" else [])


def test_another_administrators_grant_does_not_approve_this_actor():
    sid, admin, other = _creator(), _admin(), _admin()
    g = _minted(other, sid)
    with db() as conn, conn.transaction(force_rollback=True):
        assert spend(conn, other, g) == "ok"
        assert conn.execute(SET_RATE, (sid, 1000, None, REASON, admin)).fetchone() == ("not_authorized", None)
    assert _rows(sid) == []


def test_a_spent_grant_approves_nothing_later_even_if_the_caller_ignores_the_refusal():
    """The same change would be possible again (another fee was set in between), so only the grant refuses it."""
    sid, admin = _creator(), _admin()
    g = _minted(admin, sid, 1000)
    with db() as conn, conn.transaction():
        assert spend(conn, admin, g) == "ok"
        assert conn.execute(SET_RATE, (sid, 1000, None, REASON, admin)).fetchone()[0] == "set"
    assert _rate_set(sid, 900, admin)[0] == "set"
    with db() as conn, conn.transaction():
        assert spend(conn, admin, g) == "consumed"
        assert conn.execute(SET_RATE, (sid, 1000, None, REASON, admin)).fetchone() == ("step_up_required", None)
    assert [r["fee_bp"] for r in _rows(sid)] == [1000, 900]


def test_one_grant_makes_one_change_in_its_own_transaction():
    sid, admin, at = _creator(), _admin(), _in(1)
    g = _minted(admin, sid, 1000, at)
    with db() as conn, pytest.raises(REFUSED, match="needs its own"), conn.transaction():
        assert spend(conn, admin, g) == "ok"
        assert conn.execute(SET_RATE, (sid, 1000, at, REASON, admin)).fetchone()[0] == "set"
        conn.execute(SET_RATE, (sid, 900, at + timedelta(days=1), REASON, admin))
    assert _rows(sid) == []  # one transaction: the refusal undid the first change too


@pytest.mark.parametrize("first_commits", [True, False])
def test_two_calls_with_one_grant_at_the_same_time_make_one_change(first_commits):
    """The second caller waits for the first one's transaction. First committed: the grant is spent, and a caller that
    goes on regardless still writes nothing. First rolled back: the grant was not spent, and the second may use it."""
    sid, admin = _creator(), _admin()
    g = _minted(admin, sid)
    out, started = {}, threading.Event()

    def second():
        with db() as conn, conn.transaction():
            started.set()
            out["consume"] = spend(conn, admin, g)
            out["set"] = conn.execute(SET_RATE, (sid, 1000, None, REASON, admin)).fetchone()[0]

    t = threading.Thread(target=second)
    with db() as conn, conn.transaction(force_rollback=not first_commits):
        assert spend(conn, admin, g) == "ok"
        t.start()
        assert started.wait(10)
        t.join(1)
        assert t.is_alive() and out == {}  # held by the first caller's lock on the grant
        assert conn.execute(SET_RATE, (sid, 1000, None, REASON, admin)).fetchone()[0] == "set"
    t.join(20)
    assert not t.is_alive()
    assert out["consume"] == ("consumed" if first_commits else "ok")
    assert out["set"] != "set" if first_commits else out["set"] == "set"
    assert [(r["fee_bp"], r["stepup_grant_id"]) for r in _rows(sid)] == [(1000, g["grant_id"])]


# ── a start is at most 366 days ahead (owner, Q-85) ─────────────────────────────

# No grant is presented: the limit answers before the grant is asked for, so 'step_up_required' means "admitted".
ADMITTED = ("step_up_required", None)
TOO_FAR = ("effective_too_far", None)


@pytest.mark.parametrize("zone", ["UTC", "Asia/Kolkata", "America/New_York"])
def test_a_start_is_at_most_exactly_366_days_ahead_to_the_microsecond(zone):
    """One transaction, so now() stands still: the limit itself is admitted, one microsecond later is not."""
    sid, admin = _creator(), _admin()
    with db() as conn, conn.transaction():
        conn.execute("SELECT set_config('TimeZone', %s, true)", (zone,))
        now, limit = (t.astimezone(UTC) for t in conn.execute("SELECT now(), now() + interval '8784 hours'").fetchone())
        assert limit - now == timedelta(days=366)  # the same 366 days as the API's timedelta
        for ahead, expected in ((timedelta(0), ADMITTED), (timedelta(microseconds=1), TOO_FAR),
                                (timedelta(hours=1), TOO_FAR), (timedelta(days=1), TOO_FAR),
                                (timedelta(microseconds=-1), ADMITTED)):
            assert conn.execute(SET_RATE, (sid, 1000, limit + ahead, REASON, admin)).fetchone() == expected, ahead
        for start, expected in ((None, ADMITTED), ("infinity", TOO_FAR), ("-infinity", ("effective_in_past", None))):
            assert conn.execute(SET_RATE, (sid, 1000, start, REASON, admin)).fetchone() == expected, start
    assert _rows(sid) == []


def test_the_limit_is_the_same_instant_across_a_clock_change():
    """The function's own text with a fixed clock: 2037-03-09 12:00 UTC is summer time in New York, the same day a year
    and a day later is not. Calendar days would move the limit there by an hour; hours do not."""
    clock = "timestamptz '2037-03-09 12:00:00+00'"
    frozen = _module().SET_SQL.replace("now()", clock)
    sid, admin = _creator(), _admin()
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        conn.execute(frozen)
        for zone, calendar in (("UTC", 12), ("America/New_York", 13)):
            conn.execute("SELECT set_config('TimeZone', %s, true)", (zone,))
            assert conn.execute(f"SELECT extract(hour FROM ({clock} + interval '366 days') AT TIME ZONE 'UTC')"
                                ).fetchone()[0] == calendar  # the trap is real in this zone
            for start, expected in (("2038-03-10 12:00:00+00", ADMITTED), ("2038-03-10 17:30:00+05:30", ADMITTED),
                                    ("2038-03-10 12:00:00.000001+00", TOO_FAR), ("2038-03-10 12:59:59+00", TOO_FAR)):
                assert conn.execute(SET_RATE, (sid, 1000, start, REASON, admin)).fetchone() == expected, (zone, start)


def test_an_approved_change_at_the_limit_is_stored_and_one_beyond_it_is_refused_with_its_grant_unspent():
    sid, admin, at = _creator(), _admin(), _in(366)
    far = at + timedelta(days=1)
    g = _minted(admin, sid, 900, far)
    with db() as conn, conn.transaction(force_rollback=True):  # the caller rolls back on any answer but 'set'
        assert spend(conn, admin, g) == "ok"
        assert conn.execute(SET_RATE, (sid, 900, far, REASON, admin)).fetchone() == TOO_FAR
    with fixture_db() as conn:
        assert conn.execute("SELECT consumed_at, claimed_anchor FROM public.stepup_grants WHERE id = %s",
                            (g["grant_id"],)).fetchone() == (None, None)
    assert _rate_set(sid, 1000, admin, at=at, reason=REASON)[0] == "set"
    with fixture_db() as conn:
        assert conn.execute("SELECT fee_bp, effective_from FROM public.ledger_creator_rates WHERE streamer_id = %s",
                            (sid,)).fetchall() == [(1000, at)]


def test_no_other_function_or_role_can_schedule_a_creator_fee():
    """Every function in the database, whatever its schema: one writes the table, one (and the guard that checks it)
    knows the writer marker without which the guard refuses the owner too, and there is one version of it. No role but
    the owner may write the table, and only the API's role may run the function."""
    table = "public.ledger_creator_rates"
    with fixture_db() as conn:
        def functions(pattern: str) -> list[str]:
            return [r[0] for r in conn.execute("SELECT oid::regprocedure::text FROM pg_proc WHERE prosrc ~* %s "
                                               "ORDER BY 1", (pattern,))]
        setter = "ledger_creator_rate_set(uuid,integer,timestamp with time zone,text,uuid)"
        assert functions(r"(insert\s+into|update|merge\s+into|copy)\s+(only\s+)?(public\.)?ledger_creator_rates\M") == [
            setter]
        assert functions(r"ledger_rate_writer") == [setter, "ledger_creator_rates_guard()"]
        assert conn.execute("SELECT count(*) FROM pg_proc WHERE proname = 'ledger_creator_rate_set'").fetchone()[0] == 1
        assert conn.execute("SELECT tgenabled::text FROM pg_trigger WHERE tgrelid = %s::regclass AND tgname = "
                            "'ledger_creator_rates_guard'", (table,)).fetchone()[0] == "O"
        roles = conn.execute(
            "SELECT r.rolname, has_table_privilege(r.oid, c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE') "
            "OR has_any_column_privilege(r.oid, c.oid, 'INSERT, UPDATE'), "
            "has_function_privilege(r.oid, %s::regprocedure, 'EXECUTE') FROM pg_roles r, pg_class c "
            "WHERE c.oid = %s::regclass AND r.rolname LIKE 'hyperchat%%' AND r.oid <> c.relowner AND NOT r.rolsuper",
            (f"public.{setter}", table)).fetchall()
    assert len(roles) > 5 and [r[0] for r in roles if r[1]] == []
    assert [r[0] for r in roles if r[2]] == ["hyperchat_app"]


# ── direct database calls, by any runtime role ──────────────────────────────────

DENIED = "permission denied for ({}|schema public)"  # some roles may not even use the schema


def _logins() -> list[str]:
    """Every HyperChat role that can log in, from the catalog, except the migrator (it becomes the owner)."""
    with fixture_db() as conn:
        return [r[0] for r in conn.execute("SELECT rolname::text FROM pg_roles WHERE rolname LIKE 'hyperchat%' AND "
                                           "rolcanlogin AND NOT rolsuper AND rolname <> 'hyperchat_migrator' ORDER BY 1")]


DIRECT = """INSERT INTO public.ledger_creator_rates (streamer_id, fee_bp, tds_bp, effective_from, previous_fee_bp,
    previous_tds_bp, actor_user_id, actor_email, reason) VALUES (%s, 0, 0, now(), 1100, 0, %s, 'x@authtest.invalid',
    'test: a direct insert')"""


def test_no_runtime_role_gets_past_the_passkey_and_the_limit_with_direct_calls():
    """Every login role with its own connection, and a real active administrator as the actor. Only the API's role may
    call the function at all, and it gets the same answers as everyone who presents no, another administrator's or a
    spent approval, or a start too far ahead. No role can insert, the guard's marker set by hand or not."""
    sid, admin, other = _creator(), _admin(), _admin()
    roles = _logins()
    assert {"hyperchat_app", "hyperchat_worker", "hyperchat_lifecycle", "hyperchat_stepup", "hyperchat_ledger_poster",
            "hyperchat_readonly"} <= set(roles)
    spent = _minted(admin, sid, 900)
    with db() as conn, conn.transaction():
        assert spend(conn, admin, spent) == "ok"
    others = _minted(other, sid, 900)
    for role in roles:
        with db(role) as conn:
            for start in (None, "infinity"):
                if role == "hyperchat_app":
                    assert conn.execute(SET_RATE, (sid, 900, start, REASON, admin)).fetchone() == (
                        TOO_FAR if start else ADMITTED)
                else:
                    with pytest.raises(REFUSED, match=DENIED.format("function ledger_creator_rate_set")):
                        conn.execute(SET_RATE, (sid, 900, start, REASON, admin))
            for marker in (None, "ledger_creator_rate_set"):
                conn.execute("SET default_transaction_read_only = off")  # so that only the missing right can refuse
                with pytest.raises(REFUSED, match=DENIED.format("table ledger_creator_rates")), \
                        conn.transaction():
                    if marker:
                        conn.execute("SELECT set_config('hyperchat.ledger_rate_writer', %s, true)", (marker,))
                    conn.execute(DIRECT, (sid, admin))
    with db() as conn, conn.transaction(force_rollback=True):
        assert spend(conn, admin, spent) == "consumed"
        assert conn.execute(SET_RATE, (sid, 900, None, REASON, admin)).fetchone() == ADMITTED
        assert spend(conn, other, others) == "ok"
        assert conn.execute(SET_RATE, (sid, 900, None, REASON, admin)).fetchone() == ("not_authorized", None)
    assert _rows(sid) == []


# ── nothing calculated before the migration changes ─────────────────────────────

def _module():
    (path,) = (Path(__file__).resolve().parents[3] / "database" / "migrations" / "versions").glob("0102_*.py")
    spec = importlib.util.spec_from_file_location("_m0102", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_shipped: list[str] = []  # the texts of this tree's head, while 0102 is undone: a later migration may have changed them


def _run(step: str) -> None:
    """The migration's own upgrade() or downgrade(), as the owner, in one transaction. The upgrade also puts back what
    the head had, or every later test in this database would run on 0102's own texts."""
    module = _module()
    with fixture_db() as conn, conn.transaction():
        if step == "downgrade":
            _shipped[:] = [conn.execute("SELECT pg_get_functiondef(%s::regprocedure)", (f,)).fetchone()[0]
                           for f in (module.RATE_SET, module.HISTORY)]
        module.op = SimpleNamespace(execute=lambda sql: conn.execute(sql))
        getattr(module, step)()
        if step == "upgrade":
            for text in _shipped:
                conn.execute(text)


def test_rates_entries_and_figures_from_before_the_migration_are_equal_after_it():
    """On the functions of 0101: a default-fee creator and one with a 10 % rate stored without a grant, each with a
    posted, a partly refunded and a paid but not yet posted donation (99.95: 90 % of it ends on a half paisa, so a
    changed rounding shows). After 0102 every stored row and figure is the
    same; the waiting donation is posted with the fee of its own checkout, exactly as its twin was before."""
    def state(sids, as_of):
        with fixture_db() as conn:
            return [(conn.execute("SELECT jsonb_agg(to_jsonb(l) ORDER BY l.id) FROM public.ledger_entries l "
                                  "WHERE l.streamer_id = %s", (s,)).fetchone()[0], _rows(s),
                     conn.execute("SELECT to_jsonb(f) FROM public.ledger_payout_figures(%s, %s) f",
                                  (s, as_of)).fetchone()[0]) for s in sids]

    plain, custom = _creator(), _creator()
    _run("downgrade")
    try:
        assert _rate_set(custom, 1000, _admin(), approved=False)[0] == "set"  # what 0102 now refuses
        assert _rows(custom)[0]["stepup_grant_id"] is None
        at = _in(1 / 86400)
        waiting = {}
        for sid in (plain, custom):
            posted, _ = _paid_in(sid, "99.95", "99.95", "INR", at=at)
            refunded, pid = _paid_in(sid, "100.01", "100.01", "INR", at=at)
            assert _post(posted) == "recognized" and _post(refunded) == "recognized"
            _refund(refunded, pid, 5000, [])
            assert _post(refunded) == "reversed"
            waiting[sid] = (_paid_in(sid, "99.95", "99.95", "INR", at=at)[0], posted)
        as_of = _in(60)
        before = state((plain, custom), as_of)
    finally:
        _run("upgrade")
    assert state((plain, custom), as_of) == before
    assert all(entries for entries, _, _ in before) and before[0][2] != before[1][2]  # not empty, and the fee matters
    for sid, (did, twin) in waiting.items():
        assert _post(did) == "recognized"
        assert _entries(did) == _entries(twin)
        assert {e[9] for e in _entries(did)} == {1100 if sid == plain else 1000}


# ── the history ─────────────────────────────────────────────────────────────────

def test_the_history_shows_every_rate_newest_first_with_the_fee_in_force_now():
    sid, admin = _creator(), _admin()
    with db() as conn:
        result, empty = conn.execute(HISTORY, (admin, sid, 50, 0)).fetchone()
    assert result == "ok" and (empty["total"], empty["rates"]) == (0, [])
    assert (empty["default_fee_bp"], empty["current_fee_bp"]) == (1100, 1100)
    assert _rate_set(sid, 1000, admin, reason=REASON)[0] == "set"
    assert _rate_set(sid, 900, admin, at=_in(1), reason=REASON)[0] == "set"
    assert _rate_set(sid, 0, admin, at=_in(2), reason=REASON)[0] == "set"
    with db() as conn:
        data = conn.execute(HISTORY, (admin, sid, 50, 0)).fetchone()[1]
        pages = [conn.execute(HISTORY, (admin, sid, 1, o)).fetchone()[1]["rates"] for o in range(4)]
        assert conn.execute(HISTORY, (admin, _creator(), 50, 0)).fetchone()[1]["rates"] == []  # this creator's only
    assert (data["total"], data["current_fee_bp"]) == (3, 1000)  # a scheduled fee is not in force yet
    assert [(r["fee_bp"], r["previous_fee_bp"], r["has_grant"]) for r in data["rates"]] == [
        (0, 900, True), (900, 1000, True), (1000, 1100, True)]
    assert [r for page in pages for r in page] == data["rates"] and pages[3] == []
    assert {r["actor_user_id"] for r in data["rates"]} == {admin} and {r["reason"] for r in data["rates"]} == {REASON}
    assert set(data["rates"][0]) == {"id", "fee_bp", "tds_bp", "effective_from", "previous_fee_bp", "actor_user_id",
                                     "reason", "has_grant", "recorded_at"}  # no email, no grant id
    assert "@" not in str(data) and not any(r["stepup_grant_id"] in str(data) for r in _rows(sid))


def test_only_an_active_administrator_reads_the_history_and_bad_requests_are_refused():
    sid, admin = _creator(), _admin()
    owner = make_user("fee-hist-owner" + DOMAIN, role="streamer", streamer_id=sid)
    with db() as conn:
        for actor in (owner, _admin(active=False), _admin(role="user"), str(uuid.uuid4()), None):
            assert conn.execute(HISTORY, (actor, sid, 50, 0)).fetchone() == ("not_authorized", None), actor
        for args in ((None, 50, 0), (sid, 0, 0), (sid, 201, 0), (sid, None, 0), (sid, 50, -1), (sid, 50, 100001),
                     (sid, 50, None)):
            assert conn.execute(HISTORY, (admin, *args)).fetchone() == ("bad_request", None), args
        assert conn.execute(HISTORY, (admin, str(uuid.uuid4()), 50, 0)).fetchone() == ("not_found", None)
        with pytest.raises(REFUSED):
            conn.execute("SELECT 1 FROM public.ledger_creator_rates")


def test_the_history_route_serves_an_admin_and_refuses_everyone_else(app):
    sid = _creator()
    assert _rate_set(sid, 1000, _admin(), reason=REASON)[0] == "set"
    path = f"/api/v1/admin/ledger/creators/{sid}/fee-rates"
    creator, anonymous = new_browser(app), new_browser(app)
    signed_in(creator, "fee-route-creator" + DOMAIN)
    assert (creator.get(path).status_code, anonymous.get(path).status_code) == (403, 401)
    signed_in(app, "fee-route-root" + DOMAIN, role="admin")
    r = app.get(path)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert (r.json()["total"], r.json()["current_fee_bp"], r.json()["rates"][0]["reason"]) == (1, 1000, REASON)
    assert app.get(path, params={"limit": 201}).status_code == 422
    assert app.get(path, params={"offset": -1}).status_code == 422
    assert app.get(f"/api/v1/admin/ledger/creators/{uuid.uuid4()}/fee-rates").status_code == 404
    assert app.get("/api/v1/admin/ledger/creators/not-a-uuid/fee-rates").status_code == 404
