"""Partner Program: partnership termination. Final, admin-only, history kept; no commission rate is in force from the
termination time and none can be set afterwards. Invoice effects are owner decision OD-P5 (none exist yet)."""

from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from tests.agency.test_agency_commission_rates_db import admin, admin_id, affiliation, ceiling, post
from tests.agency.test_agency_invitations_db import INV, application, invite, redeem
from tests.agency.test_agency_portal_db import AGENCY, owner, portal  # noqa: F401 (portal: the fixture)
from tests.integration import DOMAIN, db, fixture_db, make_user, new_browser, requires_db, signed_in

pytestmark = requires_db
AFF = "/api/v1/admin/agency-affiliations"
REFUSED = psycopg.errors.InsufficientPrivilege


def test_an_admin_ends_a_partnership_finally_and_the_agency_sees_it(portal):  # noqa: F811
    b, headers, _ = owner(portal, "atm-end")
    iid, token = invite(b, headers, "atm-end-c" + DOMAIN)
    _, aff = redeem(token, application("atm-end-c", mobile="+91 96111 00001"))
    a, h = admin(portal, "atm-end-root")
    assert a.post(f"{AFF}/{aff}/terminate", json={"cause": "nope"}, headers=h).status_code == 422
    r = a.post(f"{AFF}/{aff}/terminate", json={"cause": "creator_request", "note": "creator asked"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["affiliation"]["state"] == "terminated"
    assert [e["action"] for e in r.json()["events"]] == ["created", "terminated"]
    again = a.post(f"{AFF}/{aff}/terminate", json={"cause": "admin_decision"}, headers=h)
    assert again.status_code == 409  # final
    listed = {i["id"]: i["status"] for i in b.get(INV, headers=AGENCY).json()["invitations"]}
    assert listed[iid] == "terminated"
    assert any(x["id"] == aff for x in a.get(AFF, params={"state": "terminated"}).json()["affiliations"])
    with fixture_db() as conn:
        assert conn.execute("SELECT termination_cause, termination_note FROM public.agency_affiliations "
                            "WHERE id = %s", (aff,)).fetchone() == ("creator_request", "creator asked")
        for sql in ("UPDATE public.agency_affiliations SET state = 'pending_identity' WHERE id = %s",
                    "UPDATE public.agency_affiliations SET termination_cause = 'for_cause' WHERE id = %s"):
            with pytest.raises(REFUSED):  # final: no way back, no rewrite, even as the owner
                conn.execute(sql, (aff,))


def test_a_refused_affiliation_cannot_be_terminated(portal):  # noqa: F811
    b, headers, _ = owner(portal, "atm-refused")
    make_user("atm-refused-c" + DOMAIN)
    _, token = invite(b, headers, "atm-refused-c" + DOMAIN)
    state, aff = redeem(token, application("atm-refused-c", mobile="+91 96111 00002"))
    assert state == "refused"
    a, h = admin(portal, "atm-refused-root")
    r = a.post(f"{AFF}/{aff}/terminate", json={"cause": "admin_decision"}, headers=h)
    assert r.status_code == 409


def test_no_rate_is_in_force_or_settable_after_termination(portal):  # noqa: F811
    aff, _ = affiliation(portal, "atm-rate")
    a, h = admin(portal, "atm-rate-root")
    ceiling(300)
    if True:  # the creator is on the 11 % default fee (0067)
        assert post(a, h, aff, rate=250, when=(datetime.now(UTC) + timedelta(seconds=3)).isoformat()).status_code \
            == 201
    with fixture_db() as conn:  # make the rate already in force (test-only: the definer only takes future starts)
        conn.execute("ALTER TABLE public.agency_commission_rates DISABLE TRIGGER agency_commission_rates_immutable")
        conn.execute("ALTER TABLE public.agency_commission_rates DROP CONSTRAINT agency_commission_rates_check")
        conn.execute("UPDATE public.agency_commission_rates SET effective_from = now() - interval '1 day', "
                     "created_at = now() - interval '2 days' WHERE affiliation_id = %s", (aff,))
        conn.execute("ALTER TABLE public.agency_commission_rates ADD CONSTRAINT agency_commission_rates_check "
                     "CHECK (effective_from > created_at)")
        conn.execute("ALTER TABLE public.agency_commission_rates ENABLE TRIGGER agency_commission_rates_immutable")
        assert conn.execute("SELECT public.agency_commission_rate_at(%s, now())", (aff,)).fetchone()[0] == 250
    assert a.post(f"{AFF}/{aff}/terminate", json={"cause": "agency_request"}, headers=h).status_code == 200
    with fixture_db() as conn:
        assert conn.execute("SELECT public.agency_commission_rate_at(%s, now())", (aff,)).fetchone()[0] is None
        assert conn.execute("SELECT public.agency_commission_rate_at(%s, now() - interval '1 hour')",
                            (aff,)).fetchone()[0] == 250  # history before the end is kept
    if True:  # the creator is on the 11 % default fee (0067)
        r = post(a, h, aff, rate=100)
    assert (r.status_code, r.json()["error"]) == (409, "This affiliation cannot carry a commission rate")


def test_termination_is_admin_only(portal):  # noqa: F811
    aff, _ = affiliation(portal, "atm-guard")
    creator = new_browser(portal)
    ch = signed_in(creator, "atm-guard-creator" + DOMAIN)
    assert creator.post(f"{AFF}/{aff}/terminate", json={"cause": "creator_request"}, headers=ch).status_code == 403
    agency, agency_headers, _ = owner(portal, "atm-guard-ag")
    assert agency.post(f"{AFF}/{aff}/terminate", json={"cause": "agency_request"},
                       headers=agency_headers).status_code == 401
    with db() as conn:
        assert conn.execute("SELECT public.agency_affiliation_terminate(%s, %s, 'admin_decision', NULL)",
                            (aff, aff)).fetchone()[0] == "not_authorized"
    for role in ("hyperchat_worker", "hyperchat_auth", "hyperchat_readonly"):
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("SELECT public.agency_affiliation_terminate(%s, %s, 'admin_decision', NULL)", (aff, aff))


# ── closing an agency: the partnership as a whole ─────────────────────────────────────────────────────────────────

AG = "/api/v1/admin/agencies"


def test_closing_an_agency_ends_its_partnerships_invitations_and_portal_access_at_once(portal):  # noqa: F811
    b, headers, agency_id = owner(portal, "atm-close")
    _, token = invite(b, headers, "atm-close-c" + DOMAIN)
    _, aff = redeem(token, application("atm-close-c", mobile="+91 96111 00010"))
    open_inv, _ = invite(b, headers, "atm-close-open" + DOMAIN)
    a, h = admin(portal, "atm-close-root")
    assert a.post(f"{AG}/{agency_id}/close", json={"cause": "agency_request", "note": "  "}, headers=h).status_code == 400  # a blank reason
    r = a.post(f"{AG}/{agency_id}/close", json={"cause": "agency_request", "note": "partnership ended by agreement"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["agency"]["status"] == "closed"
    assert b.get("/api/v1/agency/me", headers=AGENCY).status_code == 401  # the portal session is gone
    login = new_browser(portal).post("/api/v1/agency/auth/login",
                                     json={"email": "atm-close" + DOMAIN, "password": "Correct-Horse-9"},
                                     headers=AGENCY)
    # 0080 (OD-P5): a closure not for cause leaves the owner a restricted portal (balance and invoices only)
    assert login.status_code == 200
    restricted = new_browser(portal)
    restricted.post("/api/v1/agency/auth/login", json={"email": "atm-close" + DOMAIN, "password": "Correct-Horse-9"},
                    headers=AGENCY)
    assert restricted.get("/api/v1/agency/me", headers=AGENCY).json()["agency"]["portal_access"] == "restricted"
    assert restricted.get("/api/v1/agency/dashboard", headers=AGENCY).status_code == 403
    with fixture_db() as conn:
        assert conn.execute("SELECT state, termination_cause FROM public.agency_affiliations WHERE id = %s",
                            (aff,)).fetchone() == ("terminated", "agency_closed")
        assert conn.execute("SELECT revoked_at IS NOT NULL FROM public.agency_invitations WHERE id = %s",
                            (open_inv,)).fetchone()[0] is True
        assert conn.execute("SELECT count(*) FROM public.agency_sessions s JOIN public.agency_accounts c "
                            "ON c.id = s.account_id WHERE c.agency_id = %s AND s.revoked_at IS NULL",
                            (agency_id,)).fetchone()[0] == 2  # only the two restricted sign-ins after the closure
        event = conn.execute("SELECT action, cause, previous_status, note, affiliations_terminated, "
                             "invitations_revoked, sessions_revoked FROM public.agency_status_events "
                             "WHERE agency_id = %s", (agency_id,)).fetchone()
        with pytest.raises(REFUSED):  # final: a closed agency is never reopened, even as the owner
            conn.execute("UPDATE public.agencies SET status = 'active' WHERE id = %s", (agency_id,))
    assert event[:5] == ("closed", "agency_request", "active", "partnership ended by agreement", 1)
    assert event[5] >= 1 and event[6] >= 1
    again = a.post(f"{AG}/{agency_id}/close", json={"cause": "admin_decision", "note": "again"}, headers=h)
    assert again.status_code == 409


def test_closing_terminates_every_non_final_state_the_check_allows(portal):  # noqa: F811
    import re
    with fixture_db() as conn:  # the states come from the CHECK itself, so a state added later is covered too
        check = conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                             "WHERE conname = 'agency_affiliations_state_check'").fetchone()[0]
    states = sorted(set(re.findall(r"'([a-z_]+)'", check)) - {"refused", "terminated"})
    assert "needs_admin_review" in states and "pending_identity" in states
    b, headers, agency_id = owner(portal, "atm-every")
    activator = make_user("atm-every-act" + DOMAIN, role="admin")  # 'active' (9002) carries its activation record
    affs = {}
    for i, state in enumerate(states):
        _, token = invite(b, headers, f"atm-every-{i}" + DOMAIN)
        _, affs[state] = redeem(token, application(f"atm-every-{i}", mobile=f"+91 96112 0{i:04d}"))
        with fixture_db() as conn:  # 'ambiguous' is the one match result every non-refused state accepts
            conn.execute("UPDATE public.agency_affiliations SET state = %(s)s, match_result = 'ambiguous', "
                         "activated_at = CASE WHEN %(s)s = 'active' THEN now() END, "
                         "activated_by = CASE WHEN %(s)s = 'active' THEN %(a)s::uuid END WHERE id = %(id)s",
                         {"s": state, "a": activator, "id": affs[state]})
    a, h = admin(portal, "atm-every-root")
    r = a.post(f"{AG}/{agency_id}/close", json={"cause": "agency_request", "note": "every state ends"}, headers=h)
    assert r.status_code == 200, r.text
    with fixture_db() as conn:
        for state, aff in affs.items():
            assert conn.execute("SELECT state, termination_cause FROM public.agency_affiliations WHERE id = %s",
                                (aff,)).fetchone() == ("terminated", "agency_closed"), state


def test_closing_is_admin_only_and_the_audit_is_never_written_directly(portal):  # noqa: F811
    b, headers, agency_id = owner(portal, "atm-closeguard")
    assert b.post(f"{AG}/{agency_id}/close", json={"cause": "admin_decision", "note": "x"}, headers=headers).status_code == 401  # agency
    creator = new_browser(portal)
    ch = signed_in(creator, "atm-closeguard-creator" + DOMAIN)
    assert creator.post(f"{AG}/{agency_id}/close", json={"cause": "admin_decision", "note": "x"}, headers=ch).status_code == 403
    with db() as conn:
        assert conn.execute("SELECT public.agency_close(%s, %s, 'admin_decision', 'x')", (agency_id, agency_id)).fetchone()[0] \
            == "not_authorized"
        assert conn.execute("SELECT public.agency_affiliation_terminate(%s, %s, 'agency_closed', NULL)",
                            (agency_id, agency_id)).fetchone()[0] == "not_authorized"
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth"):
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("INSERT INTO public.agency_status_events (agency_id, action, cause, previous_status, "
                         "actor_user_id, note, affiliations_terminated, invitations_revoked, sessions_revoked) "
                         "VALUES (%s, 'closed', 'admin_decision', 'active', %s, 'x', 0, 0, 0)", (agency_id, agency_id))
    for role in ("hyperchat_worker", "hyperchat_auth", "hyperchat_readonly"):
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("SELECT public.agency_close(%s, %s, 'admin_decision', 'x')", (agency_id, agency_id))
    assert b.get("/api/v1/agency/me", headers=AGENCY).status_code == 200  # nothing was closed


def test_terminate_refuses_the_closure_only_cause(portal):  # noqa: F811
    aff, _ = affiliation(portal, "atm-cause")
    a, h = admin(portal, "atm-cause-root")
    actor = admin_id("atm-cause-root")
    with db() as conn:
        assert conn.execute("SELECT public.agency_affiliation_terminate(%s, %s, 'agency_closed', NULL)",
                            (aff, actor)).fetchone()[0] == "bad_request"
    assert a.post(f"{AFF}/{aff}/terminate", json={"cause": "agency_closed"}, headers=h).status_code == 422


def test_for_cause_is_recorded_apart_from_ordinary_ends_and_closure(portal):  # noqa: F811
    aff, _ = affiliation(portal, "atm-fc")
    a, h = admin(portal, "atm-fc-root")
    r = a.post(f"{AFF}/{aff}/terminate", json={"cause": "for_cause", "note": "chargeback fraud"}, headers=h)
    assert r.status_code == 200, r.text
    b, headers, agency_id = owner(portal, "atm-fc-ag")
    assert a.post(f"{AG}/{agency_id}/close", json={"cause": "for_cause", "note": "contract breach"},
                  headers=h).status_code == 200
    assert a.post(f"{AG}/{agency_id}/close", json={"cause": "agency_closed", "note": "x"}, headers=h).status_code \
        == 422  # set only by the closure itself
    with fixture_db() as conn:
        assert conn.execute("SELECT termination_cause FROM public.agency_affiliations WHERE id = %s",
                            (aff,)).fetchone()[0] == "for_cause"
        assert conn.execute("SELECT cause FROM public.agency_status_events WHERE agency_id = %s",
                            (agency_id,)).fetchone()[0] == "for_cause"
        with pytest.raises(psycopg.errors.CheckViolation):  # the closure cause is a closed set too
            conn.execute("INSERT INTO public.agency_status_events (agency_id, action, cause, previous_status, "
                         "actor_user_id, note, affiliations_terminated, invitations_revoked, sessions_revoked) "
                         "SELECT %s, 'closed', 'other', 'active', terminated_by, 'x', 0, 0, 0 "
                         "FROM public.agency_affiliations WHERE id = %s", (agency_id, aff))
    with db() as conn:  # and the definer takes no other cause
        assert conn.execute("SELECT public.agency_affiliation_terminate(%s, %s, 'other', NULL)",
                            (aff, admin_id("atm-fc-root"))).fetchone()[0] == "bad_request"


def test_enforced_step_up_needs_a_grant_bound_to_the_target(portal):  # noqa: F811
    from tests.onboarding.conftest import set_enforcement
    aff, _ = affiliation(portal, "atm-su")
    _, _, agency_id = owner(portal, "atm-su-ag")
    a, h = admin(portal, "atm-su-root")
    actor = admin_id("atm-su-root")
    set_enforcement("active")
    try:
        assert a.post(f"{AFF}/{aff}/terminate", json={"cause": "for_cause"}, headers=h).status_code == 403
        assert a.post(f"{AG}/{agency_id}/close", json={"cause": "admin_decision", "note": "x"},
                      headers=h).status_code == 403
        for sql, args in (("SELECT public.agency_affiliation_terminate(%s, %s, 'for_cause', NULL)", (aff, actor)),
                          ("SELECT public.agency_close(%s, %s, 'admin_decision', 'x')", (agency_id, actor))):
            with pytest.raises(REFUSED), db() as conn:  # the definer itself demands the grant
                conn.execute(sql, args)
    finally:
        set_enforcement("draft")
    with fixture_db() as conn:
        assert conn.execute("SELECT state FROM public.agency_affiliations WHERE id = %s", (aff,)).fetchone()[0] \
            != "terminated"
        assert conn.execute("SELECT status FROM public.agencies WHERE id = %s", (agency_id,)).fetchone()[0] \
            == "active"


def _race(portal, local: str, hold, after) -> tuple:  # noqa: F811
    """Run `hold(conn)` in an open transaction that closes the agency, start `after()` in a thread (it must block on
    the closure's locks), commit, and return what `after` returned."""
    import threading
    b, headers, agency_id = owner(portal, local)
    admin(portal, local + "-root")
    actor = admin_id(local + "-root")
    ctx = hold(b, headers)
    result, done = {}, threading.Event()
    with db() as conn:
        conn.execute("BEGIN")
        assert conn.execute("SELECT public.agency_close(%s, %s, 'for_cause', 'race')",
                            (agency_id, actor)).fetchone()[0] == "closed"
        worker = threading.Thread(target=lambda: (result.update(value=after(ctx)), done.set()))
        worker.start()
        assert not done.wait(1.5), "the racing call did not wait for the closure"
        conn.execute("COMMIT")
    worker.join(10)
    assert done.is_set()
    return agency_id, result["value"]


def test_a_redemption_racing_the_closure_fails_cleanly(portal):  # noqa: F811
    def hold(b, headers):
        _, token = invite(b, headers, "atm-race-c" + DOMAIN)
        return token, application("atm-race-c", mobile="+91 96111 00020")
    agency_id, (state, aff) = _race(portal, "atm-race", hold, lambda ctx: redeem(*ctx))
    assert (state, aff) == ("bad_token", None)  # the invitation was revoked under the closure's lock
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.agency_affiliations WHERE agency_id = %s AND state <> "
                            "'terminated'", (agency_id,)).fetchone()[0] == 0


def test_a_sign_in_racing_the_closure_writes_no_session(portal):  # noqa: F811
    import asyncio
    from app.agency.auth import AgencyAuthRepository

    def hold(b, headers):
        with fixture_db() as conn:
            return conn.execute("SELECT a.id::text, a.password_hash FROM public.agency_accounts a "
                                "WHERE a.email = %s", ("atm-race-in" + DOMAIN,)).fetchone()

    def sign_in(ctx):
        account_id, password_hash = ctx

        async def go():
            from contextlib import asynccontextmanager

            import psycopg as pg
            from tests.integration import PG_HOST, target
            name, port = target()

            @asynccontextmanager
            async def auth():
                conn = await pg.AsyncConnection.connect(f"host={PG_HOST} port={port} dbname={name} "
                                                         "user=hyperchat_auth", autocommit=True)
                try:
                    yield conn
                finally:
                    await conn.close()
            session = ("00000000-0000-4000-8000-00000000a7c1", "a" * 64, "b" * 64, None, None, 1, 2)
            return await AgencyAuthRepository(auth).sign_in(account_id, password_hash, None, session)
        return asyncio.run(go())
    agency_id, signed = _race(portal, "atm-race-in", hold, sign_in)
    assert signed is False
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.agency_sessions s JOIN public.agency_accounts a "
                            "ON a.id = s.account_id WHERE a.agency_id = %s AND s.revoked_at IS NULL",
                            (agency_id,)).fetchone()[0] == 0
