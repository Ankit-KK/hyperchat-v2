"""Migration 0136: rejecting a creator's or an agency's application and an administrator's rename each need a
passkey for exactly that, in draft too. The first tests use the API's own database role directly; the last ones
go through the routes. `mode`: both enforcement states."""

import psycopg
import pytest

from tests.integration import DOMAIN, csrf_headers, db, fixture_db, login, make_streamer, make_user, new_browser, requires_db
from tests.stepup.test_actor_guard_db import NOT_THE_PASSKEY, REFUSED, records
from tests.stepup.test_audit_record_rights_db import (
    REJECT,
    REOPEN,
    RENAME,
    RENAMED,
    RUNTIME,
    done,
    event,
    events,
    refused,
    together,
)
from tests.stepup.test_authorization_locks_db import STRICTER
from tests.stepup.test_mfa_api import admin_browser, ceremony, enroll
from tests.stepup.test_sec_a_f_db import GRANT, api, rejected_application, review_status  # noqa: F401
from tests.stepup.test_stepup_db import (  # noqa: F401
    CONSUME,
    admin,
    admin_session,
    as_statement,
    guards_off,
    may_reject,
    reject_params,
    verifier,
)
from tests.stepup.test_stepup_enforcement_db import grant_row, mode, set_enforcement, signup  # noqa: F401

pytestmark = requires_db
STEP_UP = "step-up"
AGENCY_REJECT = "SELECT public.agency_application_reject(%s, %s, %s)"
UNSPENT = (False, None)


def spent(statement: tuple) -> tuple:
    return grant_row(statement[1][0])


def name_of(sid: str) -> str:
    with fixture_db() as conn:
        return conn.execute("SELECT streamer_name FROM public.streamers WHERE id = %s", (sid,)).fetchone()[0]


def may_rename(uid: str, sid: str, name: str, old: str = "Auth Test") -> tuple:
    return as_statement(uid, "creator.rename", f"creator:{sid}", {"name": name, "old_name": old})


def by_admin(uid: str, sid: str, name: str, old: str = "Auth Test") -> list:
    return [(RENAME, (name, sid)), (RENAMED, (sid, old, name, uid, "admin"))]


def commit_refused(statements: list, match: str) -> None:
    """Every statement passes and COMMIT is refused."""
    with pytest.raises(REFUSED, match=match), db() as conn, conn.transaction():
        for sql, args in statements:
            conn.execute(sql, args)


def agency_application(local: str) -> str:
    with fixture_db() as conn:
        return conn.execute(
            "INSERT INTO public.agency_applications (organization_name, organization_type, country_code, "
            "representative_name, contact_email, description, terms_version, terms_sha256) VALUES ('Northwind', "
            "'agency', 'IN', 'Rep', %s, 'd', 'v1', repeat('a', 64)) RETURNING id::text",
            ((local + DOMAIN).lower(),)).fetchone()[0]


def may_reject_agency(uid: str, application: str, local: str, reason: str) -> tuple:
    return as_statement(uid, "agency.application.reject", f"agency-application:{application}",
                        {"email": (local + DOMAIN).lower(), "organization_name": "Northwind", "reason": reason})


def agency_row(application: str) -> tuple:
    with fixture_db() as conn:
        return conn.execute("SELECT review_status, rejection_reason, reviewed_by::text, (SELECT count(*) FROM "
                            "public.agency_application_events e WHERE e.application_id = a.id) "
                            "FROM public.agency_applications a WHERE id = %s", (application,)).fetchone()


# ── a creator's application ─────────────────────────────────────────────────────

def test_a_rejection_passes_once_for_exactly_what_was_approved(mode):  # noqa: F811
    a, b = admin("dp-rej-a")[0], admin("dp-rej-b")[0]
    app, other = signup("dp-rej"), signup("dp-rej-other")
    allowed = may_reject(a, app, "spam")
    refused([(REJECT, ("spam", a, app))], STEP_UP)  # no passkey, in draft too
    refused([(REJECT, ("spam", a, app))], "permission denied", "hyperchat_auth")  # 0118: it only reads them
    refused([allowed, (REJECT, ("another reason", a, app))], STEP_UP)
    refused([allowed, (REJECT, ("spam", a, other))], STEP_UP)
    refused([allowed, (REJECT, ("spam", b, app))], NOT_THE_PASSKEY)
    for wrong in ({"reason": "spam"}, {**reject_params(app, "spam"), "email": "x@example.invalid"},
                  {**reject_params(app, "spam"), "reviewed_at_us": 1}):
        refused([as_statement(a, "application.reject", f"application:{app}", wrong), (REJECT, ("spam", a, app))], STEP_UP)
    refused([as_statement(a, "application.reopen", f"application:{app}", {}), (REJECT, ("spam", a, app))], STEP_UP)
    assert review_status(app) == review_status(other) == "submitted" and events(app) == [] and spent(allowed) == UNSPENT
    with db() as conn, conn.transaction():  # a savepoint rolled back takes the rejection and its approval with it
        with pytest.raises(ZeroDivisionError), conn.transaction():
            assert conn.execute(*allowed).fetchone()[0] == "ok"
            conn.execute(REJECT, ("spam", a, app))
            raise ZeroDivisionError
    assert review_status(app) == "submitted" and spent(allowed) == UNSPENT
    refused([allowed, (REJECT, ("spam", a, app)), (REJECT, ("spam", a, other))], STEP_UP)  # one approval, one rejection
    done([allowed, (REJECT, ("spam", a, app)), event(app, "reject", a, "spam")])
    assert review_status(app) == "rejected" and events(app) == [("reject", a)] and spent(allowed)[0]
    assert records(app) == [("user_signups", a, allowed[1][0])]
    refused([("UPDATE public.user_signups SET rejection_reason = 'other' WHERE id = %s", (app,))], "approved with it")
    with db() as conn:
        assert conn.execute(*allowed).fetchone()[0] == "consumed"  # a replay


def test_an_approval_is_not_for_the_same_administrators_other_session(mode):  # noqa: F811
    a, app = admin("dp-ses-a")[0], signup("dp-ses")
    sql, (grant_id, uid, _, *rest) = may_reject(a, app, "spam")
    elsewhere = (sql, (grant_id, uid, admin_session(a), *rest))
    with db() as conn:
        assert conn.execute(*elsewhere).fetchone()[0] == "mismatch"
    refused([elsewhere, (REJECT, ("spam", a, app))], STEP_UP)
    assert review_status(app) == "submitted" and grant_row(grant_id) == UNSPENT


def test_an_application_is_not_created_already_rejected(mode):  # noqa: F811
    refused([("INSERT INTO public.user_signups (name, email, mobile_number, review_status, rejection_reason) "
              "VALUES ('S', %s, '+91 90000 00009', 'rejected', 'spam')", ("dp-born" + DOMAIN,))], "starts unreviewed")


def test_an_approval_from_before_a_decision_does_not_reject_again_after_it(mode):  # noqa: F811
    a, app = admin("dp-stale-a")[0], signup("dp-stale")
    first, unused = may_reject(a, app, "spam"), may_reject(a, app, "spam")
    done([first, (REJECT, ("spam", a, app))])
    done([as_statement(a, "application.reopen", f"application:{app}", {}), (REOPEN, (a, app))])
    refused([unused, (REJECT, ("spam", a, app))], STEP_UP)
    done([may_reject(a, app, "spam"), (REJECT, ("spam", a, app))])
    assert review_status(app) == "rejected" and spent(unused) == UNSPENT


def test_race_two_rejections_of_one_application_spend_one_approval():
    a, b, app = admin("dp-race-a")[0], admin("dp-race-b")[0], signup("dp-race")
    keys = {who: may_reject(who, app, "spam") for who in (a, b)}
    out = together(*[lambda w=w: done([keys[w], (REJECT, ("spam", w, app)), event(app, "reject", w, "spam")])
                     for w in (a, b)])
    assert sorted(type(o).__name__ for o in out) == ["InsufficientPrivilege", "NoneType"], out
    winner, loser = (a, b) if out[0] is None else (b, a)
    assert events(app) == [("reject", winner)] and spent(keys[loser]) == UNSPENT and spent(keys[winner])[0]


def test_race_one_approval_used_twice_at_once_rejects_once():
    a, app = admin("dp-race2-a")[0], signup("dp-race2")
    key = may_reject(a, app, "spam")

    def use():
        with db() as conn, conn.transaction():
            result = conn.execute(*key).fetchone()[0]
            if result == "ok":
                conn.execute(REJECT, ("spam", a, app))
            return result
    assert sorted(together(use, use)) == ["consumed", "ok"] and review_status(app) == "rejected"


# ── an agency's application ─────────────────────────────────────────────────────

def test_an_agency_rejection_passes_once_for_exactly_what_was_approved(mode):  # noqa: F811
    a, b = admin("dp-ag-a")[0], admin("dp-ag-b")[0]
    app, other = agency_application("dp-ag"), agency_application("dp-ag-other")
    allowed = may_reject_agency(a, app, "dp-ag", "spam")
    refused([allowed, (AGENCY_REJECT, (app, a, "another reason"))], STEP_UP)
    refused([allowed, (AGENCY_REJECT, (other, a, "spam"))], STEP_UP)
    refused([allowed, (AGENCY_REJECT, (app, b, "spam"))], NOT_THE_PASSKEY)
    refused([may_reject_agency(a, app, "dp-ag-other", "spam"), (AGENCY_REJECT, (app, a, "spam"))], STEP_UP)
    assert agency_row(app) == agency_row(other) == ("submitted", None, None, 0) and spent(allowed) == UNSPENT
    done([allowed, (AGENCY_REJECT, (app, a, " spam "))])  # trimmed by the database: the same reason
    assert agency_row(app) == ("rejected", "spam", a, 1) and spent(allowed)[0]
    with db() as conn:
        assert conn.execute(*allowed).fetchone()[0] == "consumed"
        assert conn.execute(AGENCY_REJECT, (app, a, "spam")).fetchone()[0] == "not_reviewable"


def test_an_agency_rejection_without_a_passkey_writes_nothing_even_when_the_caller_commits(verifier):  # noqa: F811
    set_enforcement("draft")
    a, app = admin("dp-ag-none")[0], agency_application("dp-ag-none")
    with db() as conn:
        assert conn.execute(AGENCY_REJECT, (app, a, "spam")).fetchone()[0] == "step_up_required"
        assert conn.execute(AGENCY_REJECT, (app, a, "  ")).fetchone()[0] == "reason_required"  # needs no passkey
    assert agency_row(app) == ("submitted", None, None, 0)
    set_enforcement("active")
    try:
        refused([(AGENCY_REJECT, (app, a, "spam"))], "step-up required")
    finally:
        set_enforcement("draft")


def test_race_two_rejections_of_one_agency_application_leave_one():
    a, b, app = admin("dp-agr-a")[0], admin("dp-agr-b")[0], agency_application("dp-agr")
    keys = {who: may_reject_agency(who, app, "dp-agr", "spam") for who in (a, b)}

    def reject(who):
        with db() as conn, conn.transaction():
            assert conn.execute(*keys[who]).fetchone()[0] == "ok"
            result = conn.execute(AGENCY_REJECT, (app, who, "spam")).fetchone()[0]
            if result != "rejected":
                raise LookupError(result)
        return who
    out = together(lambda: reject(a), lambda: reject(b))
    (winner,) = [o for o in out if isinstance(o, str)]
    assert [str(o) for o in out if o != winner] == ["not_reviewable"]
    assert agency_row(app) == ("rejected", "spam", winner, 1)
    assert spent(keys[b if winner == a else a]) == UNSPENT


# ── a rename ────────────────────────────────────────────────────────────────────

def test_an_administrators_rename_passes_once_for_exactly_what_was_approved(mode):  # noqa: F811
    a, b = admin("dp-ren-a")[0], admin("dp-ren-b")[0]
    sid, other = make_streamer("authtest-dp-ren"), make_streamer("authtest-dp-ren2")
    allowed = may_rename(a, sid, "New name")
    refused(by_admin(a, sid, "New name"), STEP_UP)  # no passkey, in draft too
    refused([allowed, *by_admin(a, sid, "Other name")], STEP_UP)
    refused([allowed, *by_admin(a, other, "New name")], STEP_UP)
    refused([allowed, *by_admin(b, sid, "New name")], NOT_THE_PASSKEY)
    refused([may_rename(a, sid, "New name", "Another"), *by_admin(a, sid, "New name")], STEP_UP)
    # approved for a name the creator does not have: COMMIT refuses it
    commit_refused([may_rename(a, sid, "New name", "Another"), *by_admin(a, sid, "New name", "Another")],
                   "only together with its record")
    assert name_of(sid) == name_of(other) == "Auth Test" and spent(allowed) == UNSPENT
    done([allowed, *by_admin(a, sid, "New name")])
    assert name_of(sid) == "New name" and spent(allowed)[0]


def test_no_name_changes_without_its_record_whatever_the_api_says(verifier):  # noqa: F811
    set_enforcement("draft")
    owner = make_user("dp-silent-owner" + DOMAIN)
    sid = make_streamer("authtest-dp-silent", user_id=owner)
    missing = "only together with its record"
    commit_refused([(RENAME, ("Silent", sid))], missing)
    commit_refused([(RENAME, ("Silent", sid)), (RENAMED, (sid, "Something else", "Silent", owner, "owner"))], missing)
    # two renames, one record: the first change has none
    commit_refused([(RENAME, ("Step", sid)), (RENAME, ("Silent", sid)),
                    (RENAMED, (sid, "Step", "Silent", owner, "owner"))], missing)
    assert name_of(sid) == "Auth Test"
    done([(RENAME, ("Auth Test", sid))])  # the same name again is no change
    done([(RENAME, ("By owner", sid)), (RENAMED, (sid, "Auth Test", "By owner", owner, "owner"))])  # no passkey needed
    assert name_of(sid) == "By owner"


def test_an_approval_from_before_another_rename_is_stale(mode):  # noqa: F811
    owner, a = make_user("dp-ren-st-owner" + DOMAIN), admin("dp-ren-st")[0]
    sid = make_streamer("authtest-dp-ren-st", user_id=owner)
    allowed = may_rename(a, sid, "New name")
    done([(RENAME, ("By owner", sid)), (RENAMED, (sid, "Auth Test", "By owner", owner, "owner"))])
    commit_refused([allowed, *by_admin(a, sid, "New name")], "only together with its record")
    refused([allowed, *by_admin(a, sid, "New name", "By owner")], STEP_UP)
    assert name_of(sid) == "By owner" and spent(allowed) == UNSPENT


@pytest.mark.parametrize("level", STRICTER)
def test_an_administrators_rename_is_refused_at_a_stricter_isolation_level(level):
    """With its approval, and the record alone: neither may decide on an older snapshot."""
    name = f"dp-ren-iso-{int(level)}"  # nothing is cleared between the two levels
    a, sid = admin(name)[0], make_streamer(f"authtest-{name}")
    allowed = may_rename(a, sid, "New name")
    for statements in ([allowed, *by_admin(a, sid, "New name")], by_admin(a, sid, "New name")):
        with db() as conn:
            conn.isolation_level = level
            with pytest.raises(psycopg.errors.InvalidTransactionState, match="READ COMMITTED"), conn.transaction():
                for sql, args in statements:
                    conn.execute(sql, args)
    assert name_of(sid) == "Auth Test" and spent(allowed) == UNSPENT
    done([allowed, *by_admin(a, sid, "New name")])
    assert name_of(sid) == "New name"


# ── what the audit log says about each record ───────────────────────────────────

def test_only_the_api_may_ask_and_an_old_grant_is_not_called_proof(verifier):  # noqa: F811
    set_enforcement("draft")
    a, app, noted = admin("dp-proof")[0], signup("dp-proof"), signup("dp-proof-note")
    done([may_reject(a, app, "spam"), (REJECT, ("spam", a, app))])
    ask = "SELECT public.admin_record_proof('user_signups', %s)"
    for role in RUNTIME:
        if role != "hyperchat_app":
            refused([(ask, (app,))], "permission denied", role)
    with db() as conn:
        assert conn.execute(ask, (app,)).fetchone()[0] == "passkey"
        assert conn.execute(ask, (noted,)).fetchone()[0] is None
        note = conn.execute(event(noted, "note", a)[0] + " RETURNING id::text", event(noted, "note", a)[1]).fetchone()[0]
        assert conn.execute("SELECT public.admin_record_proof('application_events', %s)", (note,)).fetchone()[0] == "session"
        with pytest.raises(REFUSED):
            conn.execute("SELECT 1 FROM public.stepup_actor_records")
    with guards_off("stepup_actor_records") as conn:  # a record from before 0135
        conn.execute("UPDATE public.stepup_actor_records SET xact = NULL WHERE source_id = %s", (app,))
    with db() as conn:
        assert conn.execute(ask, (app,)).fetchone()[0] is None


# ── through the routes ──────────────────────────────────────────────────────────

def test_the_three_routes_name_exactly_what_to_approve_and_take_nothing_else(api):  # noqa: F811
    b, h = admin_browser(api, "dp-http")
    auth = enroll(api, b, h, "dp-http" + DOMAIN)
    owner = make_user("dp-http-owner" + DOMAIN)
    sid = make_streamer("authtest-dp-http", user_id=owner)
    app, partner = signup("dp-http-app"), agency_application("dp-http-ag")
    calls = (
        ("POST", f"/api/v1/admin/applications/{app}/reject", {"reason": " Not  a fit "},
         {"action": "application.reject", "target": f"application:{app}", "params": reject_params(app, "Not a fit")}),
        ("POST", f"/api/v1/admin/agency-applications/{partner}/reject", {"reason": " Not  a fit "},
         {"action": "agency.application.reject", "target": f"agency-application:{partner}",
          "params": {"email": ("dp-http-ag" + DOMAIN).lower(), "organization_name": "Northwind", "reason": "Not a fit"}}),
        ("PUT", "/api/v1/dashboard/streamers/authtest-dp-http/name", {"name": " By  Admin "},
         {"action": "creator.rename", "target": f"creator:{sid}", "params": {"name": "By Admin", "old_name": "Auth Test"}}))
    second, h2 = admin_browser(api, "dp-http-2")
    for method, url, body, want in calls:
        r = b.request(method, url, json=body, headers=h)
        assert (r.status_code, r.json()["reason"], r.json()["step_up"]) == (403, "step_up_required", want), r.text
        key = next(iter(body))
        grant = ceremony(b, h, auth, want["action"], want["target"], want["params"])["grant_id"]
        r = b.request(method, url, json={key: "Something else"}, headers={**h, GRANT: grant})
        assert (r.status_code, r.json()["reason"], r.json()["detail"]) == (403, "step_up_refused", "mismatch"), r.text
        # another administrator with the first one's approval
        r = second.request(method, url, json=body, headers={**h2, GRANT: grant})
        assert (r.status_code, r.json()["reason"]) == (403, "step_up_refused"), r.text
        third = new_browser(api)  # the same administrator signed in once more
        r = login(third, "dp-http" + DOMAIN)
        r = third.request(method, url, json=body, headers={**csrf_headers(r), GRANT: grant})
        assert (r.status_code, r.json()["reason"], r.json()["detail"]) == (403, "step_up_refused", "mismatch"), r.text
        r = b.request(method, url, json=body, headers={**h, GRANT: grant})
        assert r.status_code == 200, r.text
        r = b.request(method, url, json=body, headers={**h, GRANT: grant})
        # no second effect: already that name, already decided, or (an agency's, asked of the passkey first) used up
        assert r.status_code == (200 if method == "PUT" else 403 if "agency" in url else 409), r.text
    assert name_of(sid) == "By Admin" and agency_row(partner)[:2] == ("rejected", "Not a fit")
    log = b.get("/api/v1/admin/audit", params={"limit": 50}).json()["events"]
    proofs = {e["action"]: e["proof"] for e in log if e["subject_id"] in (app, partner, sid)}
    assert proofs["reject"] == proofs["application_reject"] == proofs["name_changed"] == "passkey", proofs


def test_the_same_change_with_and_without_a_passkey_differs_only_in_its_proof(api):  # noqa: F811
    b, h = admin_browser(api, "dp-both")
    auth = enroll(api, b, h, "dp-both" + DOMAIN)
    without, with_ = rejected_application("dp-both-1"), rejected_application("dp-both-2")
    grant = ceremony(b, h, auth, "application.reopen", f"application:{with_}", {})["grant_id"]
    for app, headers in ((without, h), (with_, {**h, GRANT: grant})):
        r = b.post(f"/api/v1/admin/applications/{app}/reopen", json={"note": "again"}, headers=headers)
        assert r.status_code == 200, r.text
    log = b.get("/api/v1/admin/audit", params={"limit": 50}).json()["events"]
    (one,), (two,) = ([e for e in log if e["subject_id"] == app and e["action"] == "reopen"] for app in (without, with_))
    assert (one["proof"], two["proof"]) == ("session", "passkey")
    own = {"proof", "subject_id", "created_at"}
    assert {k: v for k, v in one.items() if k not in own} == {k: v for k, v in two.items() if k not in own}


def test_an_expired_approval_and_text_nobody_could_approve_are_refused(api):  # noqa: F811
    b, h = admin_browser(api, "dp-exp")
    auth = enroll(api, b, h, "dp-exp" + DOMAIN)
    app = signup("dp-exp-app")
    url = f"/api/v1/admin/applications/{app}/reject"
    grant = ceremony(b, h, auth, "application.reject", f"application:{app}", reject_params(app, "x"))["grant_id"]
    with guards_off("stepup_grants") as conn:
        conn.execute("UPDATE public.stepup_grants SET created_at = now() - interval '1 hour', expires_at = now() - "
                     "interval '59 minutes' WHERE id = %s", (grant,))
    r = b.post(url, json={"reason": "x"}, headers={**h, GRANT: grant})
    assert (r.status_code, r.json()["reason"], r.json()["detail"]) == (403, "step_up_refused", "expired"), r.text
    assert b.post(url, json={"reason": "bell \x07"}, headers=h).status_code == 400
    assert review_status(app) == "submitted"


def test_the_owner_renames_without_a_passkey_and_an_expected_refusal_comes_first(api):  # noqa: F811
    make_user("dp-own" + DOMAIN)
    with fixture_db() as conn:
        owner = conn.execute("SELECT id::text FROM public.users WHERE email = %s", ("dp-own" + DOMAIN,)).fetchone()[0]
    make_streamer("authtest-dp-own", user_id=owner)
    url = "/api/v1/dashboard/streamers/authtest-dp-own/name"
    o = new_browser(api)
    h = csrf_headers(login(o, "dp-own" + DOMAIN))
    b, admin_h = admin_browser(api, "dp-own-admin")
    assert b.put(url, json={"name": "Auth Test"}, headers=admin_h).json()["result"] == "unchanged"  # nothing to approve
    for i in range(3):
        assert o.put(url, json={"name": f"Mine {i}"}, headers=h).status_code == 200
    assert b.put(url, json={"name": "Late"}, headers=admin_h).status_code == 429  # refused before anybody is asked
