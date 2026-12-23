"""Partner Program 11.16 (migration 0120): termination requests from the agency or the creator's owner, decided by an
administrator. Real app, scratch database, synthetic rows only. Partnerships are `pending_identity` here (the state a
redemption leaves; #285 adds `active`): termination works from every state but refused and terminated."""

import importlib.util
import pathlib
import re
import threading
import time
from types import SimpleNamespace

import psycopg
import pytest

from tests.agency.test_agency_commission_rates_db import _mobile, admin, admin_id
from tests.agency.test_agency_invitations_db import application, invite, redeem
from tests.agency.test_agency_portal_db import AGENCY, PASSWORD, owner, portal  # noqa: F401 (portal: the fixture)
from tests.integration import (DOMAIN, FIXTURE_ROLE, db, fixture_db, make_streamer, new_browser, requires_db,
                               signed_in, update_streamer)

pytestmark = requires_db
AFF = "/api/v1/admin/agency-affiliations"
ADM = "/api/v1/admin/agency-termination-requests"
LIST_A = "/api/v1/agency/termination-requests"
REFUSED = psycopg.errors.InsufficientPrivilege


def ask_url(invitation: str) -> str:
    return f"/api/v1/agency/invitations/{invitation}/termination-request"


def creator_url(local: str, tail: str = "") -> str:
    return f"/api/v1/dashboard/streamers/authtest-{local}/agency/termination-request{tail}"


def partnership(app, local: str) -> SimpleNamespace:
    """An agency owner (signed in), one partnership with a creator whose owner is signed in as well."""
    with fixture_db() as conn:  # a test makes more agencies than one address may apply for in an hour
        conn.execute("DELETE FROM public.rate_limits WHERE endpoint LIKE 'agency-application:%'")
    b, headers, agency_id = owner(app, local)
    invitation, token = invite(b, headers, local + "-c" + DOMAIN)
    signup = application(local + "-c", mobile=_mobile(local))
    state, aff = redeem(token, signup)
    assert state == "pending_identity"
    streamer = make_streamer("authtest-" + local)
    with fixture_db() as conn:
        conn.execute("UPDATE public.user_signups SET review_status = 'approved', reviewed_at = now(), streamer_id = %s, "
                     "email_confirmed_at = coalesce(email_confirmed_at, now()) WHERE id = %s", (streamer, signup))
    cb = new_browser(app)
    ch = signed_in(cb, local + "-owner" + DOMAIN)
    with db() as conn:
        uid = conn.execute("SELECT id::text FROM public.users WHERE email = %s", (local + "-owner" + DOMAIN,)).fetchone()[0]
    update_streamer(streamer, user_id=uid)
    return SimpleNamespace(b=b, h=headers, agency=agency_id, invitation=invitation, aff=aff, streamer=streamer,
                           cb=cb, ch=ch, local=local, creator_user=uid)


def ask(p, reason=None):
    return p.b.post(ask_url(p.invitation), json={} if reason is None else {"reason": reason}, headers=p.h)


def creator_ask(p, reason=None):
    return p.cb.post(creator_url(p.local), json={} if reason is None else {"reason": reason}, headers=p.ch)


def aff_row(aff: str) -> tuple:
    with fixture_db() as conn:
        return conn.execute("SELECT state, terminated_at IS NOT NULL, termination_cause, termination_note "
                            "FROM public.agency_affiliations WHERE id = %s", (aff,)).fetchone()


def request_row(rid: str) -> tuple:
    with fixture_db() as conn:
        return conn.execute("SELECT state, closed_at IS NOT NULL, closed_by_user_id::text, decision_note "
                            "FROM public.agency_termination_requests WHERE id = %s", (rid,)).fetchone()


def footprint(p) -> tuple:
    """Everything a request must not touch: the partnership row, the rate in force, holds, invoices and accruals."""
    with fixture_db() as conn:
        return (conn.execute("SELECT to_jsonb(f)::text FROM public.agency_affiliations f WHERE id = %s",
                             (p.aff,)).fetchone()[0],
                conn.execute("SELECT public.agency_commission_rate_at(%s, now())", (p.aff,)).fetchone()[0],
                conn.execute("SELECT (SELECT count(*) FROM public.agency_for_cause_holds WHERE agency_id = %s), "
                             "(SELECT count(*) FROM public.agency_invoices WHERE agency_id = %s), "
                             "(SELECT count(*) FROM public.agency_commission_accruals WHERE agency_id = %s), "
                             "(SELECT status FROM public.agencies WHERE id = %s)",
                             (p.agency,) * 4).fetchone())


def _thread(fn, results: dict) -> threading.Thread:
    """A thread whose exception is kept in `results`, to be raised after the join (a deadlock says DeadlockDetected)."""
    def target():
        try:
            fn()
        except BaseException as exc:
            results[f"error in {fn.__name__}"] = exc
    return threading.Thread(target=target)


def _raise_thread_errors(results: dict) -> None:
    errors = {k: v for k, v in results.items() if k.startswith("error in ")}
    assert not errors, f"a thread failed: {errors}"


# ── asking, seeing, withdrawing ─────────────────────────────────────────────────────────────────────────────────

def test_the_agency_asks_sees_only_its_own_request_and_nothing_else_changes(portal):  # noqa: F811
    p = partnership(portal, "tr-agency")
    before = footprint(p)
    r = ask(p, "  We want out  ")
    assert r.status_code == 201, r.text
    asked = r.json()["request"]
    assert (asked["state"], asked["reason"], asked["invitation_id"], asked["closed_at"]) == ("open", "We want out",
                                                                                           p.invitation, None)
    assert footprint(p) == before  # a request alone changes nothing
    assert ask(p).status_code == 409 and ask(p).json()["error"].startswith("A request to end")  # one open request
    listed = p.b.get(LIST_A, headers=AGENCY).json()["requests"]
    assert [(x["id"], x["state"], x["reason"], x["invitation_id"]) for x in listed] == [
        (asked["id"], "open", "We want out", p.invitation)]
    assert set(listed[0]) == {"id", "state", "reason", "created_at", "closed_at", "invitation_id"}
    assert p.cb.get(creator_url(p.local)).json() == {"request": None}  # the creator is not told
    creator_view = p.cb.get(f"/api/v1/dashboard/streamers/authtest-{p.local}/agency").json()["partnership"]
    assert creator_view["status"] == "pending" and "request" not in str(creator_view)
    withdrawn = p.b.post(f"/api/v1/agency/termination-requests/{asked['id']}/withdraw", headers=p.h)
    assert withdrawn.status_code == 200 and withdrawn.json()["state"] == "withdrawn"
    assert p.b.post(f"/api/v1/agency/termination-requests/{asked['id']}/withdraw", headers=p.h).status_code == 409
    assert ask(p, "Second thoughts, then again").status_code == 201  # a withdrawn request frees the slot
    assert footprint(p) == before
    assert request_row(asked["id"])[0] == "withdrawn"


def test_the_creators_owner_asks_and_the_agency_never_sees_it(portal):  # noqa: F811
    p = partnership(portal, "tr-creator")
    before = footprint(p)
    assert p.cb.get(creator_url(p.local)).json() == {"request": None}
    r = creator_ask(p, "The terms changed")
    assert r.status_code == 201, r.text
    mine = r.json()["request"]
    assert mine["state"] == "open" and mine["reason"] == "The terms changed" and set(mine) == {
        "id", "state", "reason", "created_at", "closed_at"}
    assert p.cb.get(creator_url(p.local)).json()["request"]["id"] == mine["id"]
    assert footprint(p) == before
    assert p.b.get(LIST_A, headers=AGENCY).json() == {"requests": []}  # the agency sees no creator request
    assert "request" not in str(p.b.get("/api/v1/agency/invitations", headers=AGENCY).json())
    assert p.b.post(f"/api/v1/agency/termination-requests/{mine['id']}/withdraw", headers=p.h).status_code == 404
    assert creator_ask(p).status_code == 409  # one open request per partnership and side
    both = ask(p, "the agency also asks")  # the other side's answer does not depend on the creator's request
    assert both.status_code == 201, both.text
    done = p.cb.post(creator_url(p.local, "/withdraw"), headers=p.ch)
    assert done.status_code == 200 and done.json()["state"] == "withdrawn"
    assert p.cb.post(creator_url(p.local, "/withdraw"), headers=p.ch).status_code == 404  # nothing open
    assert creator_ask(p).status_code == 201


def test_a_side_cannot_tell_whether_the_other_side_has_asked(portal):  # noqa: F811
    asked, quiet = partnership(portal, "tr-blind-a"), partnership(portal, "tr-blind-b")
    assert creator_ask(asked, "first").status_code == 201  # only on `asked` has the creator asked
    shape = lambda r: (r.status_code, sorted(r.json()["request"]) if r.status_code == 201 else r.json())  # noqa: E731
    assert shape(ask(asked, "x")) == shape(ask(quiet, "x"))  # the agency's first answer is identical
    assert shape(ask(asked, "y")) == shape(ask(quiet, "y"))  # and so is its repeat (409 on both)
    assert ask(asked, "y").status_code == 409
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.agency_termination_requests WHERE affiliation_id = %s "
                            "AND state = 'open'", (asked.aff,)).fetchone()[0] == 2  # both sides open at once


def test_an_approval_ends_the_partnership_and_closes_the_other_sides_request_with_it(portal):  # noqa: F811
    p = partnership(portal, "tr-both")
    a, h = admin(portal, "tr-both-root")
    mine = ask(p).json()["request"]["id"]
    theirs = creator_ask(p).json()["request"]["id"]
    assert a.post(f"{ADM}/{theirs}/approve", json={"note": "the creator's"}, headers=h).status_code == 200
    assert aff_row(p.aff)[:3] == ("terminated", True, "creator_request")
    assert request_row(theirs)[0] == "approved" and request_row(mine)[0] == "closed"
    assert p.b.get(LIST_A, headers=AGENCY).json()["requests"][0]["state"] == "closed"
    assert a.post(f"{ADM}/{mine}/approve", json={"note": "late"}, headers=h).status_code == 409


def test_only_the_creators_owner_may_use_the_creator_routes(portal):  # noqa: F811
    p = partnership(portal, "tr-owner")
    linked = new_browser(portal)
    lh = signed_in(linked, "tr-owner-linked" + DOMAIN, streamer_id=p.streamer)
    a, ah = admin(portal, "tr-owner-root")
    stranger = new_browser(portal)
    sh = signed_in(stranger, "tr-owner-stranger" + DOMAIN)
    for client, headers, why in ((linked, lh, "linked"), (a, ah, "admin"), (stranger, sh, "stranger")):
        assert client.get(creator_url(p.local)).status_code == 403, why
        assert client.post(creator_url(p.local), json={}, headers=headers).status_code == 403, why
        assert client.post(creator_url(p.local, "/withdraw"), headers=headers).status_code == 403, why
    assert linked.get(creator_url(p.local)).json()["error"].startswith("Only the creator's owner")
    assert new_browser(portal).get(creator_url(p.local)).status_code == 401
    assert new_browser(portal).post(creator_url(p.local), json={}).status_code in (401, 403)
    alone = make_streamer("authtest-tr-owner-alone")  # an owner with no agency
    ob = new_browser(portal)
    oh = signed_in(ob, "tr-owner-alone-owner" + DOMAIN)
    with db() as conn:
        update_streamer(alone, user_id=conn.execute("SELECT id::text FROM public.users WHERE email = %s",
                                                    ("tr-owner-alone-owner" + DOMAIN,)).fetchone()[0])
    assert ob.get("/api/v1/dashboard/streamers/authtest-tr-owner-alone/agency/termination-request").json() == {
        "request": None}
    r = ob.post("/api/v1/dashboard/streamers/authtest-tr-owner-alone/agency/termination-request", json={}, headers=oh)
    assert r.status_code == 404 and r.json()["error"] == "This creator has no agency partnership"
    assert [x for x in p.b.get(LIST_A, headers=AGENCY).json()["requests"]] == []


@pytest.mark.parametrize("body", [{"reason": "x" * 501}, {"reason": 5}, {"reason": "a\x07b"}, {"other": 1}])
def test_a_bad_reason_is_refused(portal, body):  # noqa: F811
    p = partnership(portal, "tr-bad")
    assert p.b.post(ask_url(p.invitation), json=body, headers=p.h).status_code == 422
    assert p.cb.post(creator_url(p.local), json=body, headers=p.ch).status_code == 422
    assert p.b.get(LIST_A, headers=AGENCY).json() == {"requests": []}


def test_an_agency_cannot_reach_another_agencys_partnership_or_ask_without_csrf(portal):  # noqa: F811
    p, q = partnership(portal, "tr-iso-a"), partnership(portal, "tr-iso-b")
    assert p.b.post(ask_url(q.invitation), json={}, headers=p.h).status_code == 404  # not this agency's invitation
    assert p.b.post(ask_url("not-a-uuid"), json={}, headers=p.h).status_code == 404
    assert p.b.post(ask_url(p.invitation), json={}, headers=AGENCY).status_code == 403  # no CSRF token
    assert new_browser(portal).post(ask_url(p.invitation), json={}, headers=p.h).status_code == 401
    mine = ask(p).json()["request"]["id"]
    assert q.b.post(f"/api/v1/agency/termination-requests/{mine}/withdraw", headers=q.h).status_code == 404
    assert q.b.get(LIST_A, headers=AGENCY).json() == {"requests": []}


def test_a_restricted_agency_is_refused_and_a_partnership_that_ended_cannot_be_asked_about(portal):  # noqa: F811
    p = partnership(portal, "tr-state")
    a, h = admin(portal, "tr-state-root")
    assert a.post(f"{AFF}/{p.aff}/terminate", json={"cause": "admin_decision"}, headers=h).status_code == 200
    r = ask(p)
    assert r.status_code == 409 and r.json()["error"].startswith("This partnership has already ended")
    assert creator_ask(p).status_code == 409
    q = partnership(portal, "tr-state2")
    assert a.post(f"/api/v1/admin/agencies/{q.agency}/close", json={"cause": "agency_request", "note": "ended"},
                  headers=h).status_code == 200
    restricted = new_browser(portal)
    login = restricted.post("/api/v1/agency/auth/login", json={"email": "tr-state2" + DOMAIN, "password": PASSWORD},
                            headers=AGENCY)
    rh = {**AGENCY, "x-csrf-token": login.json()["csrf_token"]}
    assert restricted.post(ask_url(q.invitation), json={}, headers=rh).status_code == 403
    assert restricted.get(LIST_A, headers=AGENCY).status_code == 403


# ── the administrator decides ──────────────────────────────────────────────────────────────────────────────────

def test_an_approval_ends_the_partnership_now_with_the_requesters_cause(portal):  # noqa: F811
    p = partnership(portal, "tr-approve")
    a, h = admin(portal, "tr-approve-root")
    rid = ask(p, "We are done").json()["request"]["id"]
    assert a.post(f"{ADM}/{rid}/approve", json={}, headers=h).status_code == 422  # a note is required
    r = a.post(f"{ADM}/{rid}/approve", json={"note": "agreed with the agency"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["request"]["state"] == "approved" and r.json()["request"]["affiliation_state"] == "terminated"
    assert aff_row(p.aff) == ("terminated", True, "agency_request", "agreed with the agency")
    assert request_row(rid)[:2] == ("approved", True) and request_row(rid)[3] == "agreed with the agency"
    with fixture_db() as conn:  # the time is the moment of approval: one transaction, one timestamp
        assert conn.execute("SELECT f.terminated_at = t.closed_at FROM public.agency_termination_requests t "
                            "JOIN public.agency_affiliations f ON f.id = t.affiliation_id WHERE t.id = %s",
                            (rid,)).fetchone()[0] is True
        assert conn.execute("SELECT status FROM public.streamers WHERE id = %s", (p.streamer,)).fetchone()[0] == "active"
        assert conn.execute("SELECT is_active FROM public.users WHERE id = %s", (p.creator_user,)).fetchone()[0] is True
    shown = p.b.get(LIST_A, headers=AGENCY).json()["requests"][0]
    assert shown["state"] == "approved" and "agreed with the agency" not in str(shown)  # never the note
    view = p.cb.get(f"/api/v1/dashboard/streamers/authtest-{p.local}/agency").json()["partnership"]
    assert view["status"] == "terminated" and "agency_request" not in str(view)
    again = a.post(f"{ADM}/{rid}/approve", json={"note": "again"}, headers=h)
    assert again.status_code == 409 and again.json()["error"] == "This request is no longer open"
    assert a.post(f"{ADM}/{rid}/refuse", json={"note": "late"}, headers=h).status_code == 409


def test_a_creator_requests_approval_uses_the_creator_cause_and_the_creator_keeps_working(portal):  # noqa: F811
    p = partnership(portal, "tr-capprove")
    a, h = admin(portal, "tr-capprove-root")
    rid = creator_ask(p, "We parted ways").json()["request"]["id"]
    assert a.post(f"{ADM}/{rid}/approve", json={"note": "creator's wish"}, headers=h).status_code == 200
    assert aff_row(p.aff)[:3] == ("terminated", True, "creator_request")
    assert p.cb.get(creator_url(p.local)).json()["request"]["state"] == "approved"
    assert p.b.get(LIST_A, headers=AGENCY).json() == {"requests": []}  # the agency still never sees a creator's request
    listed = {i["id"]: i["status"] for i in p.b.get("/api/v1/agency/invitations", headers=AGENCY).json()["invitations"]}
    assert listed[p.invitation] == "terminated"


def test_a_refusal_changes_nothing_and_the_requester_may_ask_again(portal):  # noqa: F811
    p = partnership(portal, "tr-refuse")
    a, h = admin(portal, "tr-refuse-root")
    before = footprint(p)
    rid = ask(p).json()["request"]["id"]
    assert a.post(f"{ADM}/{rid}/refuse", json={"note": ""}, headers=h).status_code == 422
    r = a.post(f"{ADM}/{rid}/refuse", json={"note": "not now"}, headers=h)
    assert r.status_code == 200 and r.json()["request"]["state"] == "refused" and r.json()["request"]["decision_note"] == "not now"
    assert footprint(p) == before and aff_row(p.aff)[0] == "pending_identity"
    shown = p.b.get(LIST_A, headers=AGENCY).json()["requests"][0]
    assert shown["state"] == "refused" and "not now" not in str(shown)
    assert ask(p, "again").status_code == 201


def test_only_an_administrator_decides_and_the_queue_is_theirs(portal):  # noqa: F811
    p = partnership(portal, "tr-admin")
    a, h = admin(portal, "tr-admin-root")
    rid = ask(p, "private reason").json()["request"]["id"]
    for client, headers in ((p.cb, p.ch), (p.b, p.h), (new_browser(portal), AGENCY)):
        assert client.get(ADM, headers=headers).status_code in (401, 403)
        assert client.post(f"{ADM}/{rid}/approve", json={"note": "x"}, headers=headers).status_code in (401, 403)
    queue = a.get(ADM).json()["requests"]
    mine = next(x for x in queue if x["id"] == rid)
    assert (mine["side"], mine["state"], mine["reason"], mine["affiliation_id"], mine["agency_id"]) == (
        "agency", "open", "private reason", p.aff, p.agency)
    assert a.get(f"{ADM}/{rid}").json()["request"]["id"] == rid
    assert a.get(ADM, params={"state": "bogus"}).status_code == 400
    assert any(x["id"] == rid for x in a.get(ADM, params={"state": "all"}).json()["requests"])
    assert a.get(f"{ADM}/00000000-0000-0000-0000-000000000000").status_code == 404
    assert a.post(f"{ADM}/not-a-uuid/approve", json={"note": "x"}, headers=h).status_code == 404
    with db() as conn:  # the definer checks the administrator too
        assert conn.execute("SELECT public.agency_termination_request_decide(%s, %s, 'approve', 'x')",
                            (rid, p.creator_user)).fetchone()[0] == "not_authorized"


# ── the partnership ends another way first ─────────────────────────────────────────────────────────────────────

def test_an_open_request_closes_with_the_partnership_whichever_way_it_ends(portal):  # noqa: F811
    a, h = admin(portal, "tr-ends-root")
    p = partnership(portal, "tr-ends-t")  # an administrator's termination
    rid = ask(p).json()["request"]["id"]
    assert a.post(f"{AFF}/{p.aff}/terminate", json={"cause": "admin_decision"}, headers=h).status_code == 200
    assert request_row(rid)[:2] == ("closed", True) and request_row(rid)[2:] == (None, None)
    assert p.b.get(LIST_A, headers=AGENCY).json()["requests"][0]["state"] == "closed"
    q = partnership(portal, "tr-ends-c")  # an agency closure
    qid = creator_ask(q).json()["request"]["id"]
    assert a.post(f"/api/v1/admin/agencies/{q.agency}/close", json={"cause": "agency_request", "note": "ended"},
                  headers=h).status_code == 200
    assert request_row(qid)[0] == "closed"
    s = partnership(portal, "tr-ends-r")  # a refusal of an ambiguous match
    sid = ask(s).json()["request"]["id"]
    with fixture_db() as conn:
        conn.execute("UPDATE public.agency_affiliations SET state = 'needs_admin_review', match_result = 'ambiguous' "
                     "WHERE id = %s", (s.aff,))
    assert a.post(f"{AFF}/{s.aff}/resolve", json={"decision": "refuse", "note": "no"}, headers=h).status_code == 200
    assert request_row(sid)[0] == "closed"
    other = partnership(portal, "tr-ends-o")  # nothing else's request is touched
    oid = ask(other).json()["request"]["id"]
    assert request_row(oid)[0] == "open"


def test_a_decision_racing_another_termination_ends_the_partnership_once_and_never_deadlocks(portal):  # noqa: F811
    admin(portal, "tr-race-root")
    admin_user = admin_id("tr-race-root")
    for round_ in range(3):
        p = partnership(portal, f"tr-race{round_}")
        rid = ask(p).json()["request"]["id"]
        gate, results = threading.Barrier(2), {}

        def decide():
            with fixture_db() as conn:
                gate.wait(10)
                results["decide"] = conn.execute("SELECT public.agency_termination_request_decide(%s, %s, 'approve', "
                                                 "'race')", (rid, admin_user)).fetchone()[0]

        def terminate():
            with fixture_db() as conn:
                gate.wait(10)
                results["terminate"] = conn.execute("SELECT public.agency_affiliation_terminate(%s, %s, "
                                                    "'admin_decision', NULL)", (p.aff, admin_user)).fetchone()[0]

        threads = [_thread(decide, results), _thread(terminate, results)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert not any(t.is_alive() for t in threads), "a deadlock"
        _raise_thread_errors(results)
        outcomes = (results["decide"], results["terminate"])
        assert outcomes in (("approved", "not_terminable"), ("not_open", "terminated")), outcomes
        state, ended, cause, _ = aff_row(p.aff)
        assert (state, ended) == ("terminated", True)
        assert cause == ("agency_request" if outcomes[0] == "approved" else "admin_decision")
        assert request_row(rid)[0] == ("approved" if outcomes[0] == "approved" else "closed")


def test_a_new_request_racing_a_termination_never_leaves_an_open_request(portal):  # noqa: F811
    admin(portal, "tr-race2-root")
    admin_user = admin_id("tr-race2-root")
    for round_ in range(3):
        p = partnership(portal, f"tr-rb{round_}")
        with fixture_db() as conn:
            acct = conn.execute("SELECT id FROM public.agency_accounts WHERE agency_id = %s", (p.agency,)).fetchone()[0]
        gate, results = threading.Barrier(2), {}

        def request():
            with fixture_db() as conn:
                gate.wait(10)
                results["ask"] = conn.execute("SELECT o_result FROM public.agency_termination_request_create_agency("
                                              "%s, %s, 'race')", (acct, p.invitation)).fetchone()[0]

        def terminate():
            with fixture_db() as conn:
                gate.wait(10)
                results["terminate"] = conn.execute("SELECT public.agency_affiliation_terminate(%s, %s, "
                                                    "'admin_decision', NULL)", (p.aff, admin_user)).fetchone()[0]

        threads = [_thread(request, results), _thread(terminate, results)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert not any(t.is_alive() for t in threads), "a deadlock"
        _raise_thread_errors(results)
        assert results["terminate"] == "terminated" and results["ask"] in ("requested", "not_requestable")
        with fixture_db() as conn:
            assert conn.execute("SELECT count(*) FROM public.agency_termination_requests WHERE affiliation_id = %s "
                                "AND state = 'open'", (p.aff,)).fetchone()[0] == 0


def test_an_approval_racing_a_withdrawal_or_an_agency_closure_terminates_at_most_once(portal):  # noqa: F811
    admin(portal, "tr-race3-root")
    admin_user = admin_id("tr-race3-root")
    for round_ in range(3):
        p = partnership(portal, f"tr-rw{round_}")
        with fixture_db() as conn:
            acct = conn.execute("SELECT id FROM public.agency_accounts WHERE agency_id = %s", (p.agency,)).fetchone()[0]
        rid = ask(p).json()["request"]["id"]
        gate, results = threading.Barrier(2), {}

        def decide():
            with fixture_db() as conn:
                gate.wait(10)
                results["decide"] = conn.execute("SELECT public.agency_termination_request_decide(%s, %s, 'approve', "
                                                 "'race')", (rid, admin_user)).fetchone()[0]

        def withdraw():
            with fixture_db() as conn:
                gate.wait(10)
                results["withdraw"] = conn.execute("SELECT public.agency_termination_request_withdraw(%s, %s, NULL)",
                                                   (rid, acct)).fetchone()[0]

        threads = [_thread(decide, results), _thread(withdraw, results)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert not any(t.is_alive() for t in threads), "a deadlock"
        _raise_thread_errors(results)
        outcomes = (results["decide"], results["withdraw"])
        assert outcomes in (("approved", "not_open"), ("not_open", "withdrawn")), outcomes
        if outcomes[0] == "approved":  # the approval won: the partnership ended with the requester's cause
            assert aff_row(p.aff)[:3] == ("terminated", True, "agency_request") and request_row(rid)[0] == "approved"
        else:  # the withdrawal won: nothing was terminated
            assert aff_row(p.aff)[:2] == ("pending_identity", False) and request_row(rid)[0] == "withdrawn"

    for round_ in range(3):
        q = partnership(portal, f"tr-rc{round_}")
        rid = ask(q).json()["request"]["id"]
        gate, results = threading.Barrier(2), {}

        def decide_q():
            with fixture_db() as conn:
                gate.wait(10)
                results["decide"] = conn.execute("SELECT public.agency_termination_request_decide(%s, %s, 'approve', "
                                                 "'race')", (rid, admin_user)).fetchone()[0]

        def close_q():
            with fixture_db() as conn:
                gate.wait(10)
                results["close"] = conn.execute("SELECT public.agency_close(%s, %s, 'agency_request', 'race')",
                                                (q.agency, admin_user)).fetchone()[0]

        threads = [_thread(decide_q, results), _thread(close_q, results)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert not any(t.is_alive() for t in threads), "a deadlock"
        _raise_thread_errors(results)
        assert results["close"] == "closed" and results["decide"] in ("approved", "not_open"), results
        state, ended, cause, _ = aff_row(q.aff)
        assert (state, ended) == ("terminated", True)
        assert cause == ("agency_request" if results["decide"] == "approved" else "agency_closed")
        assert request_row(rid)[0] == ("approved" if results["decide"] == "approved" else "closed")


def test_a_request_decided_withdrawn_or_closed_meanwhile_terminates_nothing(portal):  # noqa: F811
    p = partnership(portal, "tr-stale")
    a, h = admin(portal, "tr-stale-root")
    rid = ask(p).json()["request"]["id"]
    assert p.b.post(f"/api/v1/agency/termination-requests/{rid}/withdraw", headers=p.h).status_code == 200
    before = aff_row(p.aff)
    r = a.post(f"{ADM}/{rid}/approve", json={"note": "too late"}, headers=h)
    assert r.status_code == 409 and aff_row(p.aff) == before == ("pending_identity", False, None, None)
    with db() as conn:
        assert conn.execute("SELECT public.agency_termination_request_decide(%s, %s, 'refuse', 'x')",
                            (rid, admin_id("tr-stale-root"))).fetchone()[0] == "not_open"
    assert request_row(rid)[0] == "withdrawn"


# ── the database ───────────────────────────────────────────────────────────────────────────────────────────────

def test_the_database_alone_decides_who_may_ask_and_a_record_is_never_rewritten(portal):  # noqa: F811
    p = partnership(portal, "tr-db")
    q = partnership(portal, "tr-db2")
    with fixture_db() as conn:
        acct = conn.execute("SELECT id::text FROM public.agency_accounts WHERE agency_id = %s", (p.agency,)).fetchone()[0]
        other = conn.execute("SELECT id::text FROM public.agency_accounts WHERE agency_id = %s", (q.agency,)).fetchone()[0]
    for role in ("hyperchat_worker", "hyperchat_auth", "hyperchat_readonly"):
        for sql in ("SELECT * FROM public.agency_termination_request_create_agency(%s, %s, NULL)",
                    "SELECT * FROM public.agency_termination_request_create_creator(%s, %s, NULL)"):
            with pytest.raises(REFUSED), db(role) as conn:
                conn.execute(sql, (acct, p.invitation))
    for sql in ("INSERT INTO public.agency_termination_requests (affiliation_id, side, agency_account_id) "
                f"VALUES ('{p.aff}', 'agency', '{acct}')", "UPDATE public.agency_termination_requests SET state = 'closed'",
                "DELETE FROM public.agency_termination_requests"):
        with pytest.raises(REFUSED), db() as conn:  # no runtime role writes the records directly
            conn.execute(sql)
    with db() as conn:
        create = "SELECT o_result FROM public.agency_termination_request_create_agency(%s, %s, NULL)"
        assert conn.execute(create, (p.creator_user, p.invitation)).fetchone()[0] == "not_authorized"  # a user, no agency
        assert conn.execute(create, (other, p.invitation)).fetchone()[0] == "not_found"  # another agency's invitation
        assert conn.execute(create, (acct, p.aff)).fetchone()[0] == "not_found"  # an affiliation id is no invitation
        assert conn.execute("SELECT o_result FROM public.agency_termination_request_create_agency(%s, %s, %s)",
                            (acct, p.invitation, "x" * 501)).fetchone()[0] == "bad_request"
        made = "SELECT o_result FROM public.agency_termination_request_create_creator(%s, %s, NULL)"
        assert conn.execute(made, (acct, p.streamer)).fetchone()[0] == "not_authorized"  # an agency account is no user
        assert conn.execute(made, (q.creator_user, p.streamer)).fetchone()[0] == "not_authorized"  # not the owner
        rid = conn.execute("SELECT o_request_id FROM public.agency_termination_request_create_agency(%s, %s, NULL)",
                           (acct, p.invitation)).fetchone()[0]
        w = "SELECT public.agency_termination_request_withdraw(%s, %s, %s)"
        assert conn.execute(w, (rid, acct, p.creator_user)).fetchone()[0] == "bad_request"  # both or neither
        assert conn.execute(w, (rid, None, None)).fetchone()[0] == "bad_request"
        assert conn.execute(w, (rid, other, None)).fetchone()[0] == "not_found"  # another agency's account
        assert conn.execute(w, (rid, None, p.creator_user)).fetchone()[0] == "not_found"  # the creator is not its side
    with fixture_db() as conn:
        for sql in ("UPDATE public.agency_termination_requests SET reason = 'changed' WHERE id = %s",
                    "UPDATE public.agency_termination_requests SET side = 'creator' WHERE id = %s",
                    "UPDATE public.agency_termination_requests SET state = 'open' WHERE id = %s",
                    "DELETE FROM public.agency_termination_requests WHERE id = %s"):
            with pytest.raises(REFUSED):
                conn.execute(sql, (rid,))
        with pytest.raises(REFUSED):
            conn.execute("TRUNCATE public.agency_termination_requests")
        with pytest.raises(psycopg.errors.CheckViolation):  # an outcome with no note
            conn.execute("UPDATE public.agency_termination_requests SET state = 'refused', closed_at = now() "
                         "WHERE id = %s", (rid,))
        conn.execute("UPDATE public.agency_termination_requests SET state = 'withdrawn', closed_at = now() WHERE id = %s",
                     (rid,))
        for sql in ("UPDATE public.agency_termination_requests SET state = 'closed' WHERE id = %s",
                    "UPDATE public.agency_termination_requests SET closed_at = now() WHERE id = %s"):
            with pytest.raises(REFUSED):  # once closed, never again
                conn.execute(sql, (rid,))


# ── the lock order, held still at each step (no barrier, no luck) ──────────────────────────────────────────────

MIGRATION = pathlib.Path(__file__).parents[3] / "database/migrations/versions/0120_agency_termination_requests.py"


def _migration():
    spec = importlib.util.spec_from_file_location("_hyperchat_0120_lock_test", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _decide_without_the_advisory_lock() -> str:
    """The function as it was before the correction: the same text with the per-agency advisory lock taken out."""
    sql = _migration().DECIDE_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
    old, count = re.subn(r"        PERFORM pg_advisory_xact_lock\(.*?::text\)\);\n", "", sql, flags=re.S)
    assert count == 1
    return old


def _in_thread(fn) -> tuple:
    box = {}

    def target():
        try:
            box["value"] = fn()
        except BaseException as exc:  # a failure must say what it was (a deadlock), not fail later as a KeyError
            box["error"] = exc
    worker = threading.Thread(target=target)
    worker.start()
    return worker, box


def _wait_until_blocked(fragment: str) -> None:
    """The session running a statement that contains `fragment` waits for a lock."""
    deadline = time.monotonic() + 15
    with db(FIXTURE_ROLE) as monitor:
        while time.monotonic() < deadline:
            if monitor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND "
                               "wait_event_type = 'Lock' AND query LIKE %s", (f"%{fragment}%",)).fetchone()[0]:
                return
            time.sleep(0.05)
    raise AssertionError(f"nothing ran {fragment} and waited for a lock")


@pytest.mark.parametrize("fixed", [True, False], ids=["with the lock", "control: without it"])
@pytest.mark.parametrize("order", ["termination_holds_the_lock_first", "decision_holds_the_partnership_first"])
def test_a_decision_and_a_direct_termination_wait_in_one_order_and_never_deadlock(portal, order, fixed):  # noqa: F811
    """0080 takes the agency row, then 0074's per-agency advisory lock, then the partnership row. The decision calls the
    termination, so it must take the same lock BEFORE the partnership row: otherwise each holds what the other needs.
    Each order is held still at the critical point. The control puts the old function back and must deadlock."""
    admin(portal, "tr-lock-root")
    admin_user = admin_id("tr-lock-root")
    p = partnership(portal, f"tr-lk-{order[:3]}{int(fixed)}")
    rid = ask(p).json()["request"]["id"]
    with fixture_db() as conn:
        agency = str(conn.execute("SELECT agency_id FROM public.agency_affiliations WHERE id = %s", (p.aff,)).fetchone()[0])
        space = _migration().INVOICING_LOCK_SPACE
        if not fixed:
            conn.execute(_decide_without_the_advisory_lock())
    results = {}

    def decide():
        with fixture_db() as conn:
            return conn.execute("SELECT public.agency_termination_request_decide(%s, %s, 'approve', 'lock')",
                                (rid, admin_user)).fetchone()[0]

    def terminate(conn):
        return conn.execute("SELECT public.agency_affiliation_terminate(%s, %s, 'admin_decision', NULL)",
                            (p.aff, admin_user)).fetchone()[0]

    try:
        if order == "termination_holds_the_lock_first":
            # a termination that holds the agency row (shared) and the advisory lock. The connections here are
            # autocommit, so the locks live only inside this explicit transaction.
            with fixture_db() as held, held.transaction():
                held.execute("SELECT 1 FROM public.agencies WHERE id = %s FOR SHARE", (agency,))
                held.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (space, agency))
                worker, box = _in_thread(decide)
                _wait_until_blocked("agency_termination_request_decide")
                if fixed:  # the decision waits for the lock holding NOTHING of the partnership
                    with fixture_db() as probe:
                        probe.execute("SELECT 1 FROM public.agency_affiliations WHERE id = %s FOR UPDATE NOWAIT",
                                      (p.aff,))
                try:
                    results["terminate"] = terminate(held)
                except psycopg.errors.DeadlockDetected as exc:
                    results["terminate"] = exc
                    raise psycopg.Rollback() from None  # the transaction is aborted: end it, releasing its locks
            worker.join(30)
            results["decide"] = box.get("error") or box.get("value")
        else:
            # holds the request row (in a transaction, as above): the decision stops right after the partnership
            with fixture_db() as request_lock, request_lock.transaction():
                request_lock.execute("SELECT 1 FROM public.agency_termination_requests WHERE id = %s FOR UPDATE",
                                     (rid,))
                first, first_box = _in_thread(decide)
                _wait_until_blocked("agency_termination_request_decide")

                def direct():
                    with fixture_db() as conn:
                        return terminate(conn)
                second, second_box = _in_thread(direct)
                _wait_until_blocked("agency_affiliation_terminate")
            first.join(30)
            second.join(30)
            results["decide"] = first_box.get("error") or first_box.get("value")
            results["terminate"] = second_box.get("error") or second_box.get("value")
        assert not any(isinstance(v, BaseException) and not isinstance(v, psycopg.errors.DeadlockDetected)
                       for v in results.values()), results
        deadlocked = [k for k, v in results.items() if isinstance(v, psycopg.errors.DeadlockDetected)]
        if fixed:
            assert not deadlocked, f"deadlock detected: {results}"
            assert results == ({"terminate": "terminated", "decide": "not_open"}
                               if order == "termination_holds_the_lock_first"
                               else {"decide": "approved", "terminate": "not_terminable"}), results
            assert aff_row(p.aff)[:2] == ("terminated", True)
        else:
            assert deadlocked, f"the old function must deadlock in this order: {results}"
    finally:
        with fixture_db() as conn:  # the corrected function back, whatever happened
            conn.execute(_migration().DECIDE_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"))
