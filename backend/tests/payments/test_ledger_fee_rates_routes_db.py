"""A creator's platform-fee change over HTTP (7.12, migration 0067): an active admin with a passkey grant for exactly
this creator, fee, time and reason, even while enforcement is draft; prospective only, at most 366 days ahead; and no
change at all unless the database carries migration 0102's protections (gate P-3).

A change can succeed only after 0102. While the tree has no 0102 the tests marked `needs_0102` are skipped, with that
reason; once it has, nothing here can be skipped: tests/ci_guard.py fails CI unless every test of this file ran, and
prints them."""

import importlib
import re
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest

from app.ledger import fee_rates
from app.routers import ledger_fee_rates
from tests.integration import DOMAIN, ORIGIN, db, fixture_db, new_browser, requires_db, signed_in
from tests.payments.test_ledger_db import _alloc, _creator, _entries, _paid, _post
from tests.stepup.test_mfa_api import admin_browser, api, ceremony, consumed, enroll  # noqa: F401 (api: the fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
ACTION = "creator.fee_rate.set"
REASON = "the owner approved 9 % for this creator"
OFF = (503, "fee_protections_unverified")
HAS_0102 = any((Path(__file__).resolve().parents[3] / "database" / "migrations" / "versions").glob("0102_*.py"))
needs_0102 = pytest.mark.skipif(not HAS_0102, reason="a fee change needs migration 0102, which this tree does not have "
                                                     "yet: runs, and must run, in the first tree with both (PR 391)")


def migration():
    """0102's own test file: _module() and _run(step)."""
    return importlib.import_module("tests.payments.test_ledger_creator_fee_db")


@contextmanager
def before_0102():
    """The database as it was before 0102: this tree's own state without 0102, else its downgrade, then undone."""
    if not HAS_0102:
        yield
        return
    migration()._run("downgrade")
    try:
        yield
    finally:
        migration()._run("upgrade")


def answer(r) -> tuple[int, str]:
    return r.status_code, r.json().get("reason") or r.json().get("code")


def url(sid: str) -> str:
    return f"/api/v1/admin/ledger/creators/{sid}/fee-rates"


def rates(sid: str) -> list[tuple]:
    with fixture_db() as conn:
        return conn.execute("SELECT id, fee_bp, previous_fee_bp, actor_user_id::text, reason, stepup_grant_id::text, "
                            "effective_from FROM public.ledger_creator_rates WHERE streamer_id = %s ORDER BY id",
                            (sid,)).fetchall()


def iso(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@pytest.fixture
def admin(api):  # noqa: F811
    """(post, grant): post a body with an optional grant; run a real passkey ceremony for a creator and params."""
    b, headers = admin_browser(api, "fee-rate")
    auth = enroll(api, b, headers, "fee-rate" + DOMAIN)

    def post(sid, body, grant=None):
        return b.post(url(sid), headers={**headers, **({"x-step-up-grant": grant} if grant else {})}, json=body)

    def grant(sid, fee_bp, effective_from=None, reason=REASON):
        return ceremony(b, headers, auth, ACTION, f"creator:{sid}",
                        {"fee_bp": fee_bp, "effective_from": effective_from, "reason": reason})["grant_id"]
    return post, grant


def test_only_a_signed_in_admin_reaches_the_route(api):  # noqa: F811
    sid, body = _creator(), {"fee_bp": 900, "reason": REASON}
    assert new_browser(api).post(url(sid), headers=ORIGIN, json=body).status_code == 401
    user = new_browser(api)
    uh = signed_in(user, "fee-user" + DOMAIN, role="user")
    assert user.post(url(sid), headers=uh, json=body).status_code == 403
    owner = new_browser(api)
    oh = signed_in(owner, "fee-owner" + DOMAIN, role="streamer", streamer_id=sid)
    assert owner.post(url(sid), headers=oh, json=body).status_code == 403  # not even the creator's own account
    assert rates(sid) == []


# ── no change without 0102's protections in the database ────────────────────────

def test_before_0102_every_change_is_refused_and_its_grant_stays_unspent(admin):
    post, grant = admin
    sid = _creator()
    later = iso(datetime.now(UTC) + timedelta(days=2))
    changes = [{"fee_bp": 900}, {"fee_bp": 0}, {"fee_bp": 10000}, {"fee_bp": 900, "effective_from": later}]
    grants = [grant(sid, c["fee_bp"], c.get("effective_from")) for c in changes]
    with before_0102():
        for change, g in zip(changes, grants, strict=True):
            assert answer(post(sid, {**change, "reason": REASON}, g)) == OFF
            assert answer(post(sid, {**change, "reason": REASON})) == OFF  # nobody is asked to approve in vain
            assert not consumed(g)
    assert rates(sid) == []


@pytest.mark.parametrize("query", ["SELECT 1 / 0 AS o_state", "SELECT NULL AS o_state", "SELECT '' AS o_state",
                                   "SELECT 'protected' AS o_state WHERE false", "SELECT 'protected?' AS o_state",
                                   "SELECT 'protected' AS another_name", "SELECT version_num AS o_state FROM "
                                   "public.alembic_version"])
def test_an_unreadable_or_unclear_answer_refuses(admin, monkeypatch, query):
    """The last one is a missing right: hyperchat_app may not read alembic_version."""
    post, grant = admin
    sid = _creator()
    g = grant(sid, 900)
    monkeypatch.setattr(fee_rates, "PROTECTIONS", query)
    assert answer(post(sid, {"fee_bp": 900, "reason": REASON}, g)) == OFF
    assert not consumed(g) and rates(sid) == []


def test_an_unreachable_database_refuses(api, admin, monkeypatch):  # noqa: F811
    class Down:
        def connection(self, *_):
            raise psycopg.OperationalError("down")
    post, grant = admin
    sid = _creator()
    g = grant(sid, 900)
    with monkeypatch.context() as m:  # back before the app shuts down, which closes the real pool
        m.setattr(api.app.state, "db", Down())  # sign-in and step-up keep their own connection
        assert answer(post(sid, {"fee_bp": 900, "reason": REASON}, g)) == OFF
    assert not consumed(g) and rates(sid) == []


@needs_0102
def test_a_running_process_refuses_again_once_the_protections_are_gone(admin):
    """Before, after, after a downgrade (or a restore to an earlier state), after again: one API process throughout."""
    post, grant = admin
    sid = _creator()

    def change(fee_bp):
        g = grant(sid, fee_bp)
        r = post(sid, {"fee_bp": fee_bp, "reason": REASON}, g)
        return r.status_code, consumed(g), [row[1] for row in rates(sid)]
    with before_0102():
        assert change(900) == (503, False, [])
    assert change(900) == (201, True, [900])
    with before_0102():
        assert change(800) == (503, False, [900])
    assert change(800) == (201, True, [900, 800])


SETTER = "public.ledger_creator_rate_set(uuid, integer, timestamptz, text, uuid)"


def _text(old: str, new: str):
    def sql() -> tuple[str, str]:
        with fixture_db() as conn:  # this tree's own text: a migration after 0102 may have changed it
            good = conn.execute("SELECT pg_get_functiondef(%s::regprocedure)", (SETTER,)).fetchone()[0]
        assert good.count(old) == 1
        return good.replace(old, new), good
    return sql


def _guard_text() -> tuple[str, str]:
    good = migration()._module()._LEDGER.RATE_GUARD_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
    old = "IF NEW.effective_from < now() THEN"
    assert good.count(old) == 1
    return good.replace(old, "IF false THEN"), good


def _guard(when: str, condition: str = "") -> str:
    """The guard's trigger made anew, as 0067 makes it with BEFORE and no condition."""
    return ("DROP TRIGGER ledger_creator_rates_guard ON public.ledger_creator_rates; CREATE TRIGGER "
            f"ledger_creator_rates_guard {when} INSERT ON public.ledger_creator_rates FOR EACH ROW {condition} "
            "EXECUTE FUNCTION public.ledger_creator_rates_guard()")


@needs_0102
@pytest.mark.parametrize("change", [
    pytest.param(_text("IF v_from > now() + interval '8784 hours' THEN", "IF false THEN"), id="no 366-day limit"),
    pytest.param(_text("interval '8784 hours'", "interval '366 days'"), id="calendar days"),
    pytest.param(_text("IF v_grant IS NULL THEN", "IF false THEN"), id="no grant needed"),
    pytest.param(lambda: (f"ALTER FUNCTION {SETTER} RENAME TO another_setter",
                          f"ALTER FUNCTION {SETTER.replace('ledger_creator_rate_set', 'another_setter')} RENAME TO "
                          "ledger_creator_rate_set"), id="setter missing"),
    pytest.param(lambda: (f"ALTER FUNCTION {SETTER} SECURITY INVOKER", f"ALTER FUNCTION {SETTER} SECURITY DEFINER"),
                 id="not a definer"),
    pytest.param(lambda: (f"ALTER FUNCTION {SETTER} RESET search_path",
                          f"ALTER FUNCTION {SETTER} SET search_path = pg_catalog, pg_temp"), id="open search path"),
    pytest.param(lambda: ("CREATE FUNCTION public.ledger_creator_rate_set() RETURNS int LANGUAGE sql AS 'SELECT 1'",
                          "DROP FUNCTION public.ledger_creator_rate_set()"), id="a second setter"),
    pytest.param(lambda: ("ALTER TABLE public.ledger_creator_rates DISABLE TRIGGER ledger_creator_rates_guard",
                          "ALTER TABLE public.ledger_creator_rates ENABLE TRIGGER ledger_creator_rates_guard"),
                 id="guard off"),
    pytest.param(_guard_text, id="guard text"),
    pytest.param(lambda: (_guard("AFTER"), _guard("BEFORE")), id="guard after the row"),
    pytest.param(lambda: (_guard("BEFORE", "WHEN (NEW.fee_bp > 0)"), _guard("BEFORE")), id="guard with a condition"),
    pytest.param(lambda: (f"ALTER FUNCTION {SETTER} OWNER TO hyperchat_worker",
                          f"ALTER FUNCTION {SETTER} OWNER TO hyperchat_owner"), id="another owner"),
    pytest.param(lambda: ("GRANT INSERT ON public.ledger_creator_rates TO hyperchat_worker",
                          "REVOKE INSERT ON public.ledger_creator_rates FROM hyperchat_worker"), id="a role may insert"),
    pytest.param(lambda: ("GRANT DELETE ON public.ledger_creator_rates TO hyperchat_worker",
                          "REVOKE DELETE ON public.ledger_creator_rates FROM hyperchat_worker"), id="a role may delete"),
    pytest.param(lambda: ("GRANT TRUNCATE ON public.ledger_creator_rates TO hyperchat_worker",
                          "REVOKE TRUNCATE ON public.ledger_creator_rates FROM hyperchat_worker"),
                 id="a role may truncate"),
    pytest.param(lambda: ("GRANT UPDATE (fee_bp) ON public.ledger_creator_rates TO hyperchat_worker",
                          "REVOKE UPDATE (fee_bp) ON public.ledger_creator_rates FROM hyperchat_worker"),
                 id="a role may update one column"),
])
def test_a_changed_or_missing_protection_refuses_every_change(admin, change):
    post, grant = admin
    sid = _creator()
    g = grant(sid, 900)
    broken, repaired = change()
    # only a superuser may give a function to another role
    with (db("postgres") if " OWNER TO " in broken else fixture_db()) as conn:
        conn.execute(broken)
        try:
            assert answer(post(sid, {"fee_bp": 900, "reason": REASON}, g)) == OFF
            assert not consumed(g) and rates(sid) == []
        finally:
            conn.execute(repaired)
    assert post(sid, {"fee_bp": 900, "reason": REASON}, g).status_code == 201


# ── the change itself ───────────────────────────────────────────────────────────

@needs_0102
def test_no_grant_is_refused_in_draft_and_names_exactly_what_to_approve(admin):
    post, _ = admin
    with fixture_db() as conn:
        assert conn.execute("SELECT state FROM public.stepup_enforcement").fetchone()[0] == "draft"
    sid = _creator()
    r = post(sid.upper(), {"fee_bp": 900, "reason": f"  {REASON} "})
    assert r.status_code == 403, r.text
    assert r.json()["reason"] == "step_up_required"
    assert r.json()["step_up"] == {"action": ACTION, "target": f"creator:{sid}",
                                   "params": {"fee_bp": 900, "effective_from": None, "reason": REASON}}
    assert rates(sid) == []


@needs_0102
def test_a_grant_for_anything_else_is_refused_and_stays_unspent(admin):
    post, grant = admin
    sid, other = _creator(), _creator()
    later = iso(datetime.now(UTC) + timedelta(days=2))
    for wrong in (grant(other, 900), grant(sid, 800), grant(sid, 900, later), grant(sid, 900, None, REASON + "!")):
        r = post(sid, {"fee_bp": 900, "reason": REASON}, wrong)
        assert (r.status_code, r.json()["detail"]) == (403, "mismatch") and not consumed(wrong)
    assert post(sid, {"fee_bp": 900, "reason": REASON}, str(uuid.uuid4())).status_code == 403  # forged
    assert rates(sid) == [] == rates(other)


@needs_0102
def test_an_accepted_change_is_recorded_once_with_its_grant(admin):
    post, grant = admin
    sid = _creator()
    g = grant(sid, 900)
    r = post(sid, {"fee_bp": 900, "reason": REASON}, g)
    assert r.status_code == 201, r.text
    [(rate_id, fee, previous, actor, reason, stored, _)] = rates(sid)
    assert r.json() == {"rate_id": rate_id, "streamer_id": sid, "fee_bp": 900, "effective_from": None}
    with fixture_db() as conn:
        me = conn.execute("SELECT id::text FROM public.users WHERE email = %s", ("fee-rate" + DOMAIN,)).fetchone()[0]
    assert (fee, previous, actor, reason, stored) == (900, 1100, me, REASON, g) and consumed(g)
    assert post(sid, {"fee_bp": 900, "reason": REASON}, g).status_code == 403  # a grant works once
    again = grant(sid, 900)
    r = post(sid, {"fee_bp": 900, "reason": REASON}, again)
    assert (r.status_code, r.json()["code"]) == (409, "unchanged")
    assert not consumed(again) and len(rates(sid)) == 1


@needs_0102
def test_a_reason_in_any_script_hashes_the_same_in_the_database(admin):
    post, grant = admin
    sid, reason = _creator(), 'the "owner" said a\\b / ₹500 é कम शुल्क 🎉 \x7f \u2028 <ok>'
    g = grant(sid, 900, None, reason)
    r = post(sid, {"fee_bp": 900, "reason": reason}, g)
    assert r.status_code == 201, r.text
    assert [(row[4], row[5]) for row in rates(sid)] == [(reason, g)]


@needs_0102
def test_a_future_start_is_stored_exactly_and_a_schedule_is_never_rewritten(admin):
    post, grant = admin
    sid = _creator()
    when = datetime.now(UTC).replace(microsecond=0) + timedelta(days=3)  # no microseconds: still hashed as .000000
    ist = when.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat()
    g = grant(sid, 0, iso(when))
    r = post(sid, {"fee_bp": 0, "effective_from": ist, "reason": REASON}, g)
    assert r.status_code == 201, r.text
    assert r.json()["effective_from"] == iso(when)
    [(_, fee, _, _, _, stored, start)] = rates(sid)
    assert (fee, stored, start) == (0, g, when)
    sooner = when - timedelta(days=1)
    g = grant(sid, 900, iso(sooner))
    r = post(sid, {"fee_bp": 900, "effective_from": iso(sooner), "reason": REASON}, g)
    assert (r.status_code, r.json()["code"]) == (409, "not_after_latest")
    assert not consumed(g) and len(rates(sid)) == 1


@pytest.mark.parametrize("body, status", [
    ({"fee_bp": 10001}, 422), ({"fee_bp": -1}, 422), ({"fee_bp": True}, 422), ({"fee_bp": "900"}, 422), ({}, 422),
    ({"fee_bp": 900, "reason": "too short"}, 422), ({"fee_bp": 900, "reason": "x" * 501}, 422),
    ({"fee_bp": 900, "reason": "two lines\nof reason"}, 422),
    ({"fee_bp": 900, "tds_bp": 0}, 422),  # TDS has no path (L-TDS-1)
    ({"fee_bp": 900, "effective_from": "2020-01-01T00:00:00Z"}, 409),
    ({"fee_bp": 900, "effective_from": "2099-01-01T00:00:00Z"}, 400),  # it could never be taken back
    ({"fee_bp": 900, "effective_from": "9999-12-31T23:59:59-05:00"}, 400),
    ({"fee_bp": 900, "effective_from": "0001-01-01T00:00:00+05:30"}, 409),
    ({"fee_bp": 900, "effective_from": "2099-01-01T00:00:00"}, 400),  # no time zone
])
def test_a_bad_change_is_refused_before_any_approval(admin, body, status):
    post, _ = admin
    sid = _creator()
    r = post(sid, {"reason": REASON, **body})
    assert r.status_code == status, r.text
    assert rates(sid) == []


class _Noon(datetime):
    """The route's clock, stopped."""
    @classmethod
    def now(cls, tz=None):
        return datetime(2037, 3, 9, 12, tzinfo=UTC).astimezone(tz)


@needs_0102
@pytest.mark.parametrize("start, expected", [
    ("2038-03-10T12:00:00Z", "step_up_required"),  # exactly 366 days: admitted, so the approval is asked for
    ("2038-03-10T17:30:00+05:30", "step_up_required"), ("2038-03-10T08:00:00-04:00", "step_up_required"),
    ("2038-03-10T12:00:00.000001Z", "effective_too_far"), ("2038-03-10T17:30:00.000001+05:30", "effective_too_far"),
    ("2038-03-10T12:59:59Z", "effective_too_far"),  # 366 calendar days in New York, across its clock change
])
def test_a_start_is_at_most_exactly_366_days_ahead(admin, monkeypatch, start, expected):
    post, _ = admin
    sid = _creator()
    monkeypatch.setattr(ledger_fee_rates, "datetime", _Noon)
    r = post(sid, {"fee_bp": 900, "effective_from": start, "reason": REASON})
    assert answer(r) == (403 if expected == "step_up_required" else 400, expected), r.text
    assert rates(sid) == []


def test_every_answer_of_the_database_function_has_its_own_reply(admin, monkeypatch):
    """The list comes from the function itself, 0067's or 0102's. All answers are also played back here, so the two
    that 0102 adds hold before it is installed. One this release does not know is refused: no 500 and no success."""
    with fixture_db() as conn:
        body = conn.execute("SELECT prosrc FROM pg_proc WHERE proname = 'ledger_creator_rate_set'").fetchone()[0]
    answers = set(re.findall(r"SELECT '(\w+)'::text", body))
    assert {"set", "not_authorized", "unchanged"} <= answers
    expected = {"not_authorized": 403, "invalid_rate": 400, "reason_required": 400, "effective_in_past": 409,
                "effective_too_far": 400, "not_found": 404, "not_after_latest": 409, "unchanged": 409,
                "step_up_required": 403}
    assert answers - {"set"} <= expected.keys()

    async def protected(_):
        return "protected"
    monkeypatch.setattr(ledger_fee_rates, "fee_protections", protected)
    post, grant = admin
    sid = _creator()
    played = [(code, None, (status, code)) for code, status in expected.items()]
    unknown = (503, "unknown_answer")
    g = grant(sid, 900)  # one for all: no refusal spends it
    for result, rate_id, reply in [*played, ("a_later_rule", None, unknown), ("a_later_rule", 7, unknown),
                                   (None, None, unknown), ("set", None, unknown)]:
        async def refused(*_, result=result, rate_id=rate_id):
            return result, rate_id
        monkeypatch.setattr(ledger_fee_rates, "set_creator_rate", refused)
        r = post(sid, {"fee_bp": 900, "reason": REASON}, g)
        assert answer(r) == reply, r.text
        assert not consumed(g) and rates(sid) == []
        if result == "step_up_required":
            assert r.json()["step_up"]["target"] == f"creator:{sid}"


@needs_0102
def test_an_unknown_creator_is_refused_and_the_grant_stays_unspent(admin):
    post, grant = admin
    nobody = str(uuid.uuid4())
    g = grant(nobody, 900)
    assert post(nobody, {"fee_bp": 900, "reason": REASON}, g).status_code == 404 and not consumed(g)
    assert post("not-a-uuid", {"fee_bp": 900, "reason": REASON}).status_code == 404


@needs_0102
def test_a_change_never_touches_an_existing_donation_posted_or_not(admin):
    post, grant = admin
    sid = _creator()
    posted, _ = _paid(sid)
    waiting, _ = _paid(sid)
    assert _post(posted) == "recognized"
    before = _entries(posted)
    r = post(sid, {"fee_bp": 500, "reason": REASON}, grant(sid, 500))
    assert r.status_code == 201, r.text
    after, _ = _paid(sid)
    assert _post(waiting) == _post(after) == "recognized"
    assert _entries(posted) == before
    assert _alloc(posted)["snapshot"] == _alloc(waiting)["snapshot"] == (1100, 0, None)  # created before the change
    assert _alloc(after)["snapshot"] == (500, 0, r.json()["rate_id"])
