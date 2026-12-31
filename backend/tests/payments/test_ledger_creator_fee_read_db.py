"""Creator fee read (migration 0154) on PostgreSQL: the fee in force uses the poster's own rule (0067), the default is
returned as the default with no invented start, scheduled changes come soonest first from the same database time, the
fee changes are reported inactive (L-FEE-2 has no record), and only a signed-in active administrator reads it. Synthetic
accounts; real passkey ceremonies where a rate is set through its definer."""

import uuid

import pytest

from tests.integration import DOMAIN, db, fixture_db, make_user, new_browser, requires_db, signed_in
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_db import _admin, _rate_set
from tests.stepup import session_read_check

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
REASON = "test: an approved fee change"
FEE = "SELECT o_result, o_data FROM public.ledger_admin_creator_fee(%s, %s)"
KEYS = {"mode", "streamer_id", "as_of", "default_fee_bp", "current_fee_bp", "current_source", "current_effective_from",
        "current_rate_id", "scheduled_total", "scheduled", "changes_active", "changes_active_reason"}
DIRECT = ("INSERT INTO public.ledger_creator_rates (streamer_id, fee_bp, tds_bp, effective_from, previous_fee_bp, "
          "previous_tds_bp, actor_user_id, actor_email, reason) VALUES (%s, %s, 0, now() + %s::interval, 1100, 0, "
          "gen_random_uuid(), 'read@authtest.invalid', 'test: a direct schedule row') RETURNING id")


def _session(user: str, *, idle: str = "1 hour", absolute: str = "1 hour", revoked: bool = False) -> str:
    """A sign-in of this account; returns the account. A negative time has passed already."""
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, "
                     "absolute_expires_at, revoked_at) VALUES (%s, %s, %s, now() + %s::interval, now() + %s::interval, "
                     "CASE WHEN %s THEN now() - interval '1 minute' END)",
                     (user, uuid.uuid4().hex * 2, uuid.uuid4().hex * 2, idle, absolute, revoked))
    return user


def _signed_in_admin() -> str:
    return _session(_admin())


def _never_signed_in() -> str:
    """An active administrator without any sign-in (test_ledger_db's _admin has a live one)."""
    return make_user(f"fee-read-never-{uuid.uuid4().hex[:8]}{DOMAIN}", role="admin")


def _not_signed_in_administrators() -> dict:
    """Every account the reader refuses, by what is wrong with it."""
    switched_off, demoted = _signed_in_admin(), _signed_in_admin()
    with fixture_db() as conn:
        conn.execute("UPDATE public.users SET is_active = false WHERE id = %s", (switched_off,))
        conn.execute("UPDATE public.users SET role = 'user' WHERE id = %s", (demoted,))
    return {"never signed in": _never_signed_in(), "idle expired": _session(_never_signed_in(), idle="-1 minute"),
            "absolutely expired": _session(_never_signed_in(), absolute="-1 minute"),
            "revoked": _session(_never_signed_in(), revoked=True), "disabled": switched_off, "role removed": demoted,
            "not an administrator": _session(_admin(role="user")), "unknown": str(uuid.uuid4()), "nobody": None}


def _direct(conn, sid: str, fee: int, after: str) -> int:
    """A rate row written as the definer's marker allows (rolled back by the caller): only for exact times."""
    conn.execute("SELECT set_config('hyperchat.ledger_rate_writer', 'ledger_creator_rate_set', true)")
    return conn.execute(DIRECT, (sid, fee, after)).fetchone()[0]


def test_no_rate_reads_as_the_default_with_no_start_and_no_schedule():
    sid, admin = _creator(), _signed_in_admin()
    with db() as conn:
        result, data = conn.execute(FEE, (admin, sid)).fetchone()
    assert result == "ok" and set(data) == KEYS
    assert (data["current_fee_bp"], data["default_fee_bp"], data["current_source"]) == (1100, 1100, "default")
    assert (data["current_effective_from"], data["current_rate_id"]) == (None, None)  # never an invented date
    assert (data["scheduled_total"], data["scheduled"]) == (0, [])
    assert (data["changes_active"], data["changes_active_reason"]) == (False, "l_fee_2_not_recorded")


def test_the_fee_in_force_has_its_start_and_later_changes_are_scheduled_soonest_first():
    sid, admin = _creator(), _signed_in_admin()
    now_id = _rate_set(sid, 1000, admin, reason=REASON)[1]
    with fixture_db() as conn:
        d1, d2 = conn.execute("SELECT now() + interval '1 day', now() + interval '2 days'").fetchone()
    assert _rate_set(sid, 900, admin, at=d1, reason=REASON)[0] == "set"
    assert _rate_set(sid, 0, admin, at=d2, reason=REASON)[0] == "set"
    with db() as conn:
        data = conn.execute(FEE, (admin, sid)).fetchone()[1]
        assert conn.execute(FEE, (admin, _creator())).fetchone()[1]["current_source"] == "default"  # this creator's only
    with fixture_db() as conn:
        start = conn.execute("SELECT to_jsonb(effective_from) FROM public.ledger_creator_rates WHERE id = %s",
                             (now_id,)).fetchone()[0]
    assert (data["current_fee_bp"], data["current_source"], data["current_rate_id"]) == (1000, "rate", now_id)
    assert data["current_effective_from"] == start
    assert data["scheduled_total"] == 2
    assert [(r["fee_bp"], r["previous_fee_bp"], r["has_grant"]) for r in data["scheduled"]] == [
        (900, 1000, True), (0, 900, True)]
    assert set(data["scheduled"][0]) == {"id", "fee_bp", "effective_from", "previous_fee_bp", "has_grant",
                                         "recorded_at"}  # no actor email, no grant id
    assert "@" not in str(data) and data["changes_active"] is False


def test_a_start_equal_to_the_read_time_is_in_force_and_one_microsecond_later_is_scheduled():
    sid, admin = _creator(), _signed_in_admin()
    with fixture_db() as conn, conn.transaction(force_rollback=True):  # one transaction: one now()
        at = _direct(conn, sid, 1000, "0")
        later = _direct(conn, sid, 900, "1 microsecond")
        data = conn.execute(FEE, (admin, sid)).fetchone()[1]
    assert (data["current_rate_id"], data["current_fee_bp"], data["current_source"]) == (at, 1000, "rate")
    assert data["current_effective_from"] == data["as_of"]
    assert [r["id"] for r in data["scheduled"]] == [later] and data["scheduled_total"] == 1


def test_at_most_fifty_scheduled_changes_are_listed_and_the_total_counts_all():
    sid, admin = _creator(), _signed_in_admin()
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        ids = [_direct(conn, sid, 1000 - i, f"{i + 1} hours") for i in range(52)]
        data = conn.execute(FEE, (admin, sid)).fetchone()[1]
    assert data["current_source"] == "default" and data["current_effective_from"] is None
    assert data["scheduled_total"] == 52 and [r["id"] for r in data["scheduled"]] == ids[:50]


def test_only_a_signed_in_administrator_reads_it_and_bad_requests_are_refused():
    sid, admin = _creator(), _signed_in_admin()
    owner = _session(make_user("fee-read-owner" + DOMAIN, role="streamer", streamer_id=sid))
    refused = {**_not_signed_in_administrators(), "the creator": owner}
    with db("hyperchat_app") as conn:  # a direct call, past the route's own checks
        for why, actor in refused.items():
            assert conn.execute(FEE, (actor, sid)).fetchone() == ("not_authorized", None), why
        assert conn.execute(FEE, (admin, None)).fetchone() == ("bad_request", None)
        assert conn.execute(FEE, (admin, str(uuid.uuid4()))).fetchone() == ("not_found", None)


@pytest.mark.parametrize("case", session_read_check.CASES)
def test_the_read_checks_the_session_as_it_is_now(case):
    sid = _creator()
    session_read_check.CASES[case](lambda conn, who: conn.execute(FEE, (who, sid)).fetchone()[0])


def test_the_fee_route_serves_an_admin_and_refuses_everyone_else(app):
    sid = _creator()
    assert _rate_set(sid, 1000, _admin(), reason=REASON)[0] == "set"
    path = f"/api/v1/admin/ledger/creators/{sid}/fee"
    creator, anonymous = new_browser(app), new_browser(app)
    signed_in(creator, "fee-read-creator" + DOMAIN)
    assert (creator.get(path).status_code, anonymous.get(path).status_code) == (403, 401)
    signed_in(app, "fee-read-root" + DOMAIN, role="admin")
    r = app.get(path)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert (body["current_fee_bp"], body["current_source"], body["changes_active"]) == (1000, "rate", False)
    assert app.get(f"/api/v1/admin/ledger/creators/{uuid.uuid4()}/fee").status_code == 404
    assert app.get("/api/v1/admin/ledger/creators/not-a-uuid/fee").status_code == 404
