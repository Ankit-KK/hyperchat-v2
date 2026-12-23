"""Partner Program G01 (migration 0062): the public agency application form and its admin review,
through the real app on the scratch database. Synthetic rows only (contact addresses @authtest.invalid)."""

import asyncio
import hashlib
import re
import threading
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from app.agency.applications import NOTICES, status_token
from app.cli import connection_factory
from app.core.config import Settings
from app.email_delivery import EmailDeliverer
from tests.integration import (
    DOMAIN,
    ORIGIN,
    CaptureSender,
    db,
    fixture_db,
    make_user,
    new_browser,
    requires_db,
    signed_in,
)

pytestmark = requires_db
FORM = "/api/v1/public/agency-applications"
AP = "/api/v1/admin/agency-applications"
TERMS_VERSION = "2026-12-test"
TERMS_SHA = hashlib.sha256(b"agency terms (test)").hexdigest()
REFUSED = psycopg.errors.InsufficientPrivilege


@pytest.fixture
def agency_app(app):
    settings = app.app_state.settings
    settings.agency_terms_version, settings.agency_terms_sha256 = TERMS_VERSION, TERMS_SHA
    return app


def body(local: str, **extra) -> dict:
    return {"organization_name": "Northwind Talent", "organization_type": "talent_manager", "country_code": "in",
            "representative_name": "Asha Rao", "contact_email": (local + DOMAIN).upper(),
            "website": "https://northwind.example", "social_links": ["https://x.example/northwind"],
            "description": "We manage twelve gaming creators.\nMostly Hindi streams.",
            "terms_version": TERMS_VERSION, "terms_sha256": TERMS_SHA, "accept_terms": True, **extra}


def apply(app, local: str, **extra) -> str:
    r = app.post(FORM, json=body(local, **extra), headers=ORIGIN)
    assert (r.status_code, r.json()) == (201, {"status": "received"}), r.text
    with db() as conn:
        return conn.execute("SELECT id::text FROM public.agency_applications WHERE contact_email = %s "
                            "ORDER BY created_at DESC LIMIT 1", (local + DOMAIN,)).fetchone()[0]


def admin(app, name: str = "agency-boss") -> dict:
    return signed_in(app, name + DOMAIN, role="admin")


def row(aid: str) -> tuple:
    with db() as conn:
        return conn.execute("SELECT review_status, agency_id::text, rejection_reason, country_code, contact_email, "
                            "terms_version, terms_sha256 FROM public.agency_applications WHERE id = %s",
                            (aid,)).fetchone()


def events(aid: str) -> list[str]:
    with db() as conn:
        return [r[0] for r in conn.execute("SELECT action FROM public.agency_application_events "
                                           "WHERE application_id = %s ORDER BY created_at, id", (aid,))]


def test_the_form_records_the_application_and_its_accepted_terms(agency_app):
    aid = apply(agency_app, "agency-form")
    assert row(aid) == ("submitted", None, None, "IN", "agency-form" + DOMAIN, TERMS_VERSION, TERMS_SHA)
    again = agency_app.post(FORM, json=body("agency-form", organization_name="Other"), headers=ORIGIN)
    assert (again.status_code, again.json()) == (201, {"status": "received"})  # same answer, nothing stored
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.agency_applications WHERE contact_email = %s",
                            ("agency-form" + DOMAIN,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM public.users WHERE email = %s",
                            ("agency-form" + DOMAIN,)).fetchone()[0] == 0  # no account from the form


@pytest.mark.parametrize("change", [{"accept_terms": False}, {"terms_version": "old"},
                                    {"terms_sha256": "0" * 64}])
def test_only_the_current_terms_are_accepted(agency_app, change):
    r = agency_app.post(FORM, json=body("agency-terms", **change), headers=ORIGIN)
    assert (r.status_code, r.json()) == (400, {"error": "Accept the current Partner Program terms to apply"})


@pytest.mark.parametrize("change", [{"review_status": "approved"}, {"agency_id": None}, {"website": "http://x.example"},
                                    {"social_links": ["javascript:alert(1)"]}, {"organization_type": "bank"},
                                    {"country_code": "IND"}, {"organization_name": "a\x00b"},
                                    {"social_links": [f"https://x.example/{i}" for i in range(6)]}])
def test_server_controlled_and_malformed_fields_are_refused(agency_app, change):
    assert agency_app.post(FORM, json=body("agency-bad", **change), headers=ORIGIN).status_code == 422


def test_the_form_is_closed_without_configured_terms_and_needs_a_trusted_origin(app):
    r = app.post(FORM, json=body("agency-closed"), headers=ORIGIN)
    assert (r.status_code, r.json()) == (503, {"error": "Agency applications are not open right now. Please try "
                                                        "again later."})
    assert app.post(FORM, json=body("agency-closed"), headers={"origin": "https://evil.example"}).status_code == 403
    assert app.post(FORM, json=body("agency-closed")).status_code == 403


def test_admin_approval_creates_one_active_agency_and_grants_nothing_else(agency_app):
    headers = admin(agency_app)
    aid = apply(agency_app, "agency-ok")
    r = agency_app.post(f"{AP}/{aid}/approve", headers=headers)
    assert r.status_code == 200, r.text
    agency = r.json()["agency"]
    assert (agency["status"], agency["name"], agency["country_code"]) == ("active", "Northwind Talent", "IN")
    assert row(aid)[:2] == ("approved", agency["id"]) and events(aid) == ["approve"]
    again = agency_app.post(f"{AP}/{aid}/approve", headers=headers)
    assert (again.status_code, again.json()["error"]) == (409, "This application is already approved")
    assert agency_app.post(f"{AP}/{aid}/reject", json={"reason": "x"}, headers=headers).status_code == 409
    with db() as conn:  # approval creates no user, creator, membership or money record
        assert conn.execute("SELECT count(*) FROM public.users WHERE email = %s",
                            ("agency-ok" + DOMAIN,)).fetchone()[0] == 0
    # an approved address cannot apply again
    agency_app.post(FORM, json=body("agency-ok"), headers=ORIGIN)
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.agency_applications WHERE contact_email = %s",
                            ("agency-ok" + DOMAIN,)).fetchone()[0] == 1


def test_rejection_keeps_history_and_the_applicant_may_apply_again(agency_app):
    headers = admin(agency_app)
    aid = apply(agency_app, "agency-no")
    assert agency_app.post(f"{AP}/{aid}/reject", json={"reason": "  "}, headers=headers).status_code == 400
    r = agency_app.post(f"{AP}/{aid}/reject", json={"reason": "Not enough detail"}, headers=headers)
    assert r.status_code == 200 and r.json()["application"]["review_status"] == "rejected"
    assert agency_app.post(f"{AP}/{aid}/approve", headers=headers).status_code == 409
    second = apply(agency_app, "agency-no")
    assert second != aid and row(aid)[:3] == ("rejected", None, "Not enough detail") and row(second)[0] == "submitted"
    assert events(aid) == ["reject"] and events(second) == []
    listed = agency_app.get(AP, params={"status": "all", "limit": 200}).json()["applications"]
    assert {aid, second} <= {a["id"] for a in listed}
    detail = agency_app.get(f"{AP}/{aid}").json()
    assert [e["action"] for e in detail["events"]] == ["reject"] and detail["agency"] is None


@pytest.fixture
def mail(agency_app):
    """What the worker sends (migration 0112). The per-address limit counts by address, so each test uses its own."""
    sender = CaptureSender()
    with db() as conn:
        conn.execute("DELETE FROM public.rate_limits WHERE endpoint LIKE 'agency-application:%'")
    return sender


def _told(mail, *statuses: str) -> None:
    """After one pass of the worker's email loop, everything sent so far."""
    asyncio.run(EmailDeliverer(connection_factory(Settings()), mail, active=True, hash_key=Settings().auth_secret.get_secret_value(),
                               dashboard_url="https://app.example.invalid", auth_url="https://auth.example.invalid",
                               public_url="https://example.invalid").run_once())
    assert [next(s for s, text in NOTICES.items() if text in m.text) for m in mail.sent] == list(statuses)


def test_the_applicant_gets_a_receipt_and_the_decision(agency_app, mail):
    aid = apply(agency_app, "agency-mail")
    _told(mail, "submitted")
    headers = admin(agency_app)
    r = agency_app.post(f"{AP}/{aid}/reject", json={"reason": "Internal: looks fake"}, headers=headers)
    assert r.status_code == 200
    _told(mail, "submitted", "rejected")
    second = apply(agency_app, "agency-mail")
    _told(mail, "submitted", "rejected", "submitted")
    assert agency_app.post(f"{AP}/{second}/approve", headers=headers).status_code == 200
    _told(mail, "submitted", "rejected", "submitted", "approved")
    assert agency_app.post(f"{AP}/{second}/approve", headers=headers).status_code == 409
    assert agency_app.post(f"{AP}/{second}/reject", json={"reason": "x"}, headers=headers).status_code == 409
    _told(mail, "submitted", "rejected", "submitted", "approved")  # a refused decision sends nothing
    for m in mail.sent:
        assert (m.to, m.template) == ("agency-mail" + DOMAIN, "agency-application-status")
        for private in ("Northwind", "Asha", "looks fake"):  # what anyone typed on the form, and the internal reason
            assert private not in m.html and private not in m.text


def test_a_repeat_application_answers_the_same_and_only_the_address_learns_its_status(agency_app, mail):
    first = agency_app.post(FORM, json=body("agency-rep"), headers=ORIGIN)
    _told(mail, "submitted")
    again = agency_app.post(FORM, json=body("agency-rep"), headers=ORIGIN)
    _told(mail, "submitted", "submitted")
    with db() as conn:
        aid, = conn.execute("SELECT id::text FROM public.agency_applications WHERE contact_email = %s",
                            ("agency-rep" + DOMAIN,)).fetchone()
    assert agency_app.post(f"{AP}/{aid}/approve", headers=admin(agency_app)).status_code == 200
    _told(mail, "submitted", "submitted", "approved")
    approved = agency_app.post(FORM, json=body("agency-rep"), headers=ORIGIN)
    drop = ("date", "x-request-id")
    seen = [(r.status_code, r.content, {k: v for k, v in r.headers.items() if k not in drop})
            for r in (first, again, approved)]
    assert seen[0] == seen[1] == seen[2]
    _told(mail, "submitted", "submitted", "approved", "approved")
    assert agency_app.post(FORM, json=body("agency-rep"), headers=ORIGIN).status_code == 201
    _told(mail, "submitted", "submitted", "approved", "approved")  # at most 3 form-triggered emails per address and hour; the answer stays the same


def _status(app, token: str, headers=ORIGIN):
    return app.post(FORM + "/status", json={"token": token}, headers=headers)


def test_the_emailed_link_shows_the_current_status_of_that_application_only(agency_app, mail):
    """11.17: what is true now, not what was true when the email went out, and nothing the email may not say."""
    aid = apply(agency_app, "agency-link")
    _told(mail, "submitted")
    link = re.search(r"https://auth\.example\.invalid/partner-application\?token=(\S+)", mail.sent[0].text)[1]
    r = _status(agency_app, link)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    seen = r.json()
    assert set(seen) == {"status", "message", "applied_at", "decided_at"}
    assert (seen["status"], seen["message"], seen["decided_at"]) == ("submitted", NOTICES["submitted"], None)
    headers = admin(agency_app)
    assert agency_app.post(f"{AP}/{aid}/reject", json={"reason": "Internal: looks fake"},
                           headers=headers).status_code == 200
    second = apply(agency_app, "agency-link")  # its own row: the first link never tells of it
    assert agency_app.post(f"{AP}/{second}/approve", headers=headers).status_code == 200
    r = _status(agency_app, link)
    seen = r.json()
    assert (seen["status"], seen["message"]) == ("rejected", NOTICES["rejected"]) and seen["decided_at"]
    for private in ("Northwind", "Asha", "looks fake", aid, second, DOMAIN):
        assert private not in r.text
    now = datetime.now(UTC)
    secret = Settings().auth_secret.get_secret_value()
    dead = [status_token(secret, aid, now - timedelta(days=30, minutes=1)),
            status_token(secret, "00000000-0000-0000-0000-000000000000", now),
            link[:-1] + ("0" if link[-1] != "0" else "1")]
    answers = {(_status(agency_app, t).status_code, _status(agency_app, t).text) for t in dead}
    assert len(answers) == 1 and answers.pop()[0] == 400


def test_a_failed_email_changes_no_answer_and_no_decision(agency_app, mail):
    """The receipt cannot even be stored: the form and the decision do not notice."""
    async def refuse(email):
        raise RuntimeError("database down")
    agency_app.app_state.agency_applications.repo.request_receipt = refuse
    aid = apply(agency_app, "agency-fail")
    r = agency_app.post(f"{AP}/{aid}/approve", headers=admin(agency_app))
    assert r.status_code == 200 and row(aid)[0] == "approved"


def test_a_refused_form_sends_nothing(agency_app, mail):
    assert agency_app.post(FORM, json=body("agency-bad", terms_version="old"), headers=ORIGIN).status_code == 400
    agency_app.app_state.settings.agency_terms_version = ""  # the programme is closed
    assert agency_app.post(FORM, json=body("agency-bad"), headers=ORIGIN).status_code == 503
    _told(mail)


def test_review_is_admin_only_with_csrf(agency_app):
    aid = apply(agency_app, "agency-auth")
    assert agency_app.get(AP).status_code == 401
    plain = new_browser(agency_app)
    plain_headers = signed_in(plain, "agency-plain" + DOMAIN)
    assert plain.get(AP).status_code == 403
    assert plain.post(f"{AP}/{aid}/approve", headers=plain_headers).status_code == 403
    headers = admin(agency_app)
    assert agency_app.post(f"{AP}/{aid}/approve", headers=ORIGIN).status_code == 403  # no CSRF token
    assert agency_app.get(AP, params={"status": "nope"}).status_code == 400
    assert agency_app.get(f"{AP}/not-a-uuid").status_code == 404
    assert row(aid)[0] == "submitted" and headers


def test_clipwave_keys_never_reach_agency_review(agency_app):
    aid = apply(agency_app, "agency-cw")
    key = {"x-api-key": "hc_authtest-cw_" + "a" * 64, **ORIGIN}
    assert agency_app.get(AP, headers=key).status_code == 401
    assert agency_app.post(f"{AP}/{aid}/approve", headers=key).status_code == 401
    assert row(aid)[0] == "submitted"


def test_no_runtime_role_writes_the_review_or_an_agency(agency_app):
    aid = apply(agency_app, "agency-priv")
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup"):
        for sql in ("UPDATE public.agency_applications SET review_status = 'approved' WHERE id = %s",
                    "DELETE FROM public.agency_applications WHERE id = %s",
                    "INSERT INTO public.agency_application_events (application_id, action) VALUES (%s, 'approve')",
                    "INSERT INTO public.agencies (name, country_code) SELECT 'x', 'IN' WHERE %s::uuid IS NOT NULL"):
            with pytest.raises(REFUSED), db(role) as conn:
                conn.execute(sql, (aid,))
    with pytest.raises(REFUSED), db() as conn:  # the applicant's columns only
        conn.execute("INSERT INTO public.agency_applications (organization_name, organization_type, country_code, "
                     "representative_name, contact_email, description, terms_version, terms_sha256, review_status) "
                     "VALUES ('x', 'other', 'IN', 'x', 'x@authtest.invalid', 'x', 'v', %s, 'approved')", (TERMS_SHA,))
    for role in ("hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_readonly"):
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("SELECT * FROM public.agency_application_approve(%s, %s)", (aid, aid))
    with db() as conn:  # a non-admin actor
        assert conn.execute("SELECT o_result FROM public.agency_application_approve(%s, %s)",
                            (aid, aid)).fetchone()[0] == "not_authorized"
    assert row(aid)[0] == "submitted"


def test_enforced_step_up_refuses_an_approval_without_its_grant(agency_app):
    from tests.onboarding.conftest import set_enforcement
    aid = apply(agency_app, "agency-stepup")
    make_user("agency-stepup-boss" + DOMAIN, role="admin")
    with fixture_db() as conn:
        admin_id = conn.execute("SELECT id::text FROM public.users WHERE email = %s",
                                ("agency-stepup-boss" + DOMAIN,)).fetchone()[0]
    set_enforcement("active")
    try:
        with pytest.raises(REFUSED), db() as conn:
            conn.execute("SELECT * FROM public.agency_application_approve(%s, %s)", (aid, admin_id))
    finally:
        set_enforcement("draft")
    assert row(aid)[0] == "submitted"


def test_concurrent_approvals_create_exactly_one_agency(agency_app):
    aid = apply(agency_app, "agency-race")
    make_user("agency-race-boss" + DOMAIN, role="admin")
    with fixture_db() as conn:
        admin_id = conn.execute("SELECT id::text FROM public.users WHERE email = %s",
                                ("agency-race-boss" + DOMAIN,)).fetchone()[0]
    results, barrier = [], threading.Barrier(4)

    def go():
        barrier.wait()
        with db() as conn:
            results.append(conn.execute("SELECT o_result FROM public.agency_application_approve(%s, %s)",
                                        (aid, admin_id)).fetchone()[0])
    threads = [threading.Thread(target=go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["already_approved"] * 3 + ["approved"]
    assert events(aid) == ["approve"]
