"""A creator's platform-fee change over HTTP (7.12, migration 0067): an active admin with a passkey grant for exactly
this creator, fee, time and reason, even while enforcement is draft; prospective only, at most 366 days ahead; nothing
else writes a rate. Every test holds with and without migration 0102."""

import re
import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.routers import ledger_fee_rates
from tests.integration import DOMAIN, ORIGIN, fixture_db, new_browser, requires_db, signed_in
from tests.payments.test_ledger_db import _alloc, _creator, _entries, _paid, _post
from tests.stepup.test_mfa_api import admin_browser, api, ceremony, consumed, enroll  # noqa: F401 (api: the fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
ACTION = "creator.fee_rate.set"
REASON = "the owner approved 9 % for this creator"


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


def test_no_grant_is_refused_in_draft_and_names_exactly_what_to_approve(admin):
    """Before 0102 the database function accepts a missing grant while enforcement is draft: the route must not."""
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


def test_a_grant_for_anything_else_is_refused_and_stays_unspent(admin):
    post, grant = admin
    sid, other = _creator(), _creator()
    later = iso(datetime.now(UTC) + timedelta(days=2))
    for wrong in (grant(other, 900), grant(sid, 800), grant(sid, 900, later), grant(sid, 900, None, REASON + "!")):
        r = post(sid, {"fee_bp": 900, "reason": REASON}, wrong)
        assert (r.status_code, r.json()["detail"]) == (403, "mismatch") and not consumed(wrong)
    assert post(sid, {"fee_bp": 900, "reason": REASON}, str(uuid.uuid4())).status_code == 403  # forged
    assert rates(sid) == [] == rates(other)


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


def test_a_reason_in_any_script_hashes_the_same_in_the_database(admin):
    post, grant = admin
    sid, reason = _creator(), 'the "owner" said a\\b / ₹500 é कम शुल्क 🎉 \x7f \u2028 <ok>'
    g = grant(sid, 900, None, reason)
    r = post(sid, {"fee_bp": 900, "reason": reason}, g)
    assert r.status_code == 201, r.text
    assert [(row[4], row[5]) for row in rates(sid)] == [(reason, g)]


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
    assert (r.status_code, r.json().get("reason") or r.json()["code"]) == (
        403 if expected == "step_up_required" else 400, expected), r.text
    assert rates(sid) == []


def test_every_answer_of_the_database_function_has_its_own_reply(admin, monkeypatch):
    """An answer the route does not know would be a 500. The list comes from the function itself, 0067's or 0102's; the
    two that 0102 adds are also played back here, so they hold before it is installed."""
    with fixture_db() as conn:
        body = conn.execute("SELECT prosrc FROM pg_proc WHERE proname = 'ledger_creator_rate_set'").fetchone()[0]
    answers = set(re.findall(r"SELECT '(\w+)'::text", body))
    assert {"set", "not_authorized", "unchanged"} <= answers
    assert answers - {"set", "step_up_required"} <= ledger_fee_rates._REFUSALS.keys()
    post, grant = admin
    sid = _creator()
    for answer, status in (("step_up_required", 403), ("effective_too_far", 400), ("not_authorized", 403)):
        async def refused(*_, answer=answer):
            return answer, None
        monkeypatch.setattr(ledger_fee_rates, "set_creator_rate", refused)
        g = grant(sid, 900)
        r = post(sid, {"fee_bp": 900, "reason": REASON}, g)
        assert (r.status_code, r.json().get("reason") or r.json()["code"]) == (status, answer), r.text
        assert not consumed(g) and rates(sid) == []
        if answer == "step_up_required":
            assert r.json()["step_up"]["target"] == f"creator:{sid}"


def test_an_unknown_creator_is_refused_and_the_grant_stays_unspent(admin):
    post, grant = admin
    nobody = str(uuid.uuid4())
    g = grant(nobody, 900)
    assert post(nobody, {"fee_bp": 900, "reason": REASON}, g).status_code == 404 and not consumed(g)
    assert post("not-a-uuid", {"fee_bp": 900, "reason": REASON}).status_code == 404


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
