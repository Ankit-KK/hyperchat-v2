"""Partner Program (migration 0108): an admin marks an agency real or test; only the public figures read it. Real app,
scratch database, synthetic rows."""

import os
import tempfile
import uuid

import psycopg
import pytest

from app.public.repository import PublicRepository
from tests.agency.test_agency_commission_rates_db import _mobile, admin, admin_id, affiliation
from tests.agency.test_agency_invitations_db import application, invite, redeem
from tests.agency.test_agency_invoicing_db import (
    balance,
    claim,
    eligible,
    partner,
    store,  # noqa: F401 - fixture
    submit,
    threshold,
    upload,
)
from tests.agency.test_agency_portal_db import AGENCY, _routes, owner, portal  # noqa: F401 - portal: the fixture
from tests.agency.test_creator_agency_view_db import creator, url, view
from tests.alerts.test_alerts_db import run
from tests.integration import (
    DOMAIN,
    db,
    fixture_db,
    make_donation,
    make_streamer,
    mark_creators,
    new_browser,
    requires_db,
    signed_in,
)
from tests.jobs.test_jobs_db import factory
from tests.stepup.test_mfa_api import _verifier, ceremony, consumed, enroll

pytestmark = [requires_db, pytest.mark.usefixtures("passkeys")]
AG = "/api/v1/admin/agencies"
REFUSED = psycopg.errors.InsufficientPrivilege


@pytest.fixture
def passkeys(env, monkeypatch):
    """The real verifier; listed before `portal`, whose app then uses it."""
    path = os.path.join(tempfile.mkdtemp(prefix="stepup-"), "stepup.sock")
    server, thread = _verifier(path)
    monkeypatch.setenv("HYPERCHAT_STEPUP_SOCKET", path)
    yield
    server.should_exit = True
    thread.join(10)


def classifier(app, name: str) -> tuple:
    """An administrator with a passkey: (browser, headers, authenticator)."""
    b, headers = admin(app, name)
    return b, headers, enroll(app, b, headers, name + DOMAIN)


def approval(who: tuple, agency_id: str, value: str) -> dict:
    b, headers, auth = who
    grant = ceremony(b, headers, auth, "agency.classify", f"agency:{agency_id}", {"classification": value})["grant_id"]
    return {**headers, "x-step-up-grant": grant}


def classify(who: tuple, agency_id: str, value: str, reason: str = "contract on file"):
    return who[0].post(f"{AG}/{agency_id}/classification", json={"classification": value, "reason": reason},
                       headers=approval(who, agency_id, value))


def events(agency_id: str) -> list[tuple]:
    with db() as conn:  # as hyperchat_app: it may read the history
        return conn.execute("SELECT previous, classification, reason FROM public.agency_classification_events "
                            "WHERE agency_id = %s ORDER BY created_at", (agency_id,)).fetchall()


def test_an_agency_starts_unclassified_and_every_change_is_recorded(portal):  # noqa: F811
    _, _, agency_id = owner(portal, "acl-mark")
    adm = classifier(portal, "acl-mark-adm")
    b, h, _ = adm
    assert b.get(f"{AG}/{agency_id}").json()["agency"]["classification"] is None  # approval chose nothing
    assert classify(adm, agency_id, "test", "our own demo agency").json()["agency"]["classification"] == "test"
    again = classify(adm, agency_id, "test")
    assert (again.status_code, again.json()["error"]) == (409, "The agency already has this classification")
    assert b.post(f"{AG}/{agency_id}/close", json={"cause": "agency_request", "note": "done"}, headers=h).is_success
    assert classify(adm, agency_id, "real", " wrong mark ").json()["agency"]["classification"] == "real"  # closed, too
    assert events(agency_id) == [(None, "test", "our own demo agency"), ("test", "real", "wrong mark")]
    listed = {a["id"]: a["classification"] for a in b.get(AG, params={"limit": 200}).json()["agencies"]}
    assert listed[agency_id] == "real"
    for body in ({"classification": "unclassified", "reason": "x"}, {"classification": None, "reason": "x"},
                 {"classification": "test"}, {"classification": "test", "reason": " "}):
        assert b.post(f"{AG}/{agency_id}/classification", json=body,
                      headers=approval(adm, agency_id, "test")).status_code in (400, 422), body
    assert classify(adm, "00000000-0000-4000-8000-000000000000", "real").status_code == 404
    assert len(events(agency_id)) == 2


def test_every_classification_needs_the_administrators_own_passkey_also_in_draft(portal):  # noqa: F811
    from tests.onboarding.conftest import set_enforcement
    agency_browser, agency_headers, agency_id = owner(portal, "acl-auth")
    route, body = f"{AG}/{agency_id}/classification", {"classification": "real", "reason": "contract on file"}
    plain_browser = new_browser(portal)
    creator_headers = signed_in(plain_browser, "acl-auth-creator" + DOMAIN)
    assert agency_browser.post(route, json=body, headers=agency_headers).status_code == 401
    assert plain_browser.post(route, json=body, headers=creator_headers).status_code == 403
    adm = b, h, auth = classifier(portal, "acl-auth-adm")
    actor, plain = admin_id("acl-auth-adm"), admin_id("acl-auth-creator")
    other = classifier(portal, "acl-auth-adm2")
    sql = "SELECT public.agency_classify(%s, %s, 'real', 'a reason')"
    for state in ("draft", "active"):
        set_enforcement(state)
        try:
            r = b.post(route, json=body, headers=h)
            assert r.status_code == 403, state
            if state == "draft":
                assert (r.json()["reason"], r.json()["step_up"]) == ("step_up_required", {
                    "action": "agency.classify", "target": f"agency:{agency_id}", "params": {"classification": "real"}})
                with db() as conn:  # the database refuses on its own, too
                    assert conn.execute(sql, (agency_id, actor)).fetchone()[0] == "step_up_required"
                    assert conn.execute(sql, (agency_id, plain)).fetchone()[0] == "not_authorized"
            else:
                assert r.json()["reason"] == "mfa_required"  # active asks for a passkey sign-in even before that
                with pytest.raises(REFUSED), db() as conn:
                    conn.execute(sql, (agency_id, actor))
        finally:
            set_enforcement("draft")
    forged = b.post(route, json=body, headers={**h, "x-step-up-grant": str(uuid.uuid4())})
    for_test = approval(adm, agency_id, "test")  # approved as "test", sent as "real"
    mismatch = b.post(route, json=body, headers=for_test)
    theirs = b.post(route, json=body, headers={**h, "x-step-up-grant": approval(other, agency_id, "real")["x-step-up-grant"]})
    assert [r.status_code for r in (forged, mismatch, theirs)] == [403, 403, 403]
    assert not consumed(for_test["x-step-up-grant"]) and events(agency_id) == []

    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth"):
        for stmt in ("UPDATE public.agencies SET classification = 'real'",
                     "DELETE FROM public.agency_classification_events",
                     "INSERT INTO public.agency_classification_events (agency_id, classification, actor_user_id, "
                     f"grant_id, reason) VALUES ('{agency_id}', 'real', '{actor}', gen_random_uuid(), 'forged')"):
            with db(role) as conn, pytest.raises(REFUSED):
                conn.execute(stmt)
    for role in ("hyperchat_worker", "hyperchat_auth", "hyperchat_readonly"):
        with db(role) as conn, pytest.raises(REFUSED):
            conn.execute(sql, (agency_id, actor))
    assert events(agency_id) == []

    good = approval(adm, agency_id, "real")
    assert b.post(route, json=body, headers=good).status_code == 200 and consumed(good["x-step-up-grant"])
    assert b.post(route, json=body, headers=good).status_code == 403  # one approval, one change
    with fixture_db() as conn:
        assert conn.execute("SELECT actor_user_id::text, grant_id::text FROM public.agency_classification_events "
                            "WHERE agency_id = %s", (agency_id,)).fetchall() == [(actor, good["x-step-up-grant"])]
    with pytest.raises(psycopg.errors.Error, match="append-only"), fixture_db() as conn:  # the owner, too
        conn.execute("UPDATE public.agency_classification_events SET reason = 'rewritten' WHERE agency_id = %s",
                     (agency_id,))


# Everything about money or partnership that names this agency: whole rows, so a new column is covered, too.
_MONEY = {
    "affiliations": "SELECT to_jsonb(t) FROM public.agency_affiliations t WHERE agency_id = %s",
    "affiliation history": "SELECT to_jsonb(t) FROM public.agency_affiliation_events t JOIN public.agency_affiliations a "
                           "ON a.id = t.affiliation_id WHERE a.agency_id = %s",
    "commission rates": "SELECT to_jsonb(t) FROM public.agency_commission_rates t WHERE agency_id = %s",
    "accruals": "SELECT to_jsonb(t) FROM public.agency_commission_accruals t WHERE agency_id = %s",
    "block reasons": "SELECT jsonb_build_array(donation_id, public.agency_commission_block_reason(donation_id)) "
                     "FROM public.agency_commission_accruals WHERE agency_id = %s",
    "held commission": "SELECT to_jsonb(t) FROM public.agency_commission_held(%s) t",
    "eligibility": "SELECT to_jsonb(t) FROM public.agency_commission_eligibility t JOIN "
                   "public.agency_commission_accruals a ON a.donation_id = t.donation_id WHERE a.agency_id = %s",
    "invoices": "SELECT to_jsonb(t) FROM public.agency_invoices t WHERE agency_id = %s",
    "invoice balance": "SELECT to_jsonb(t) FROM public.agency_invoice_balance(%s) t",
    "invoice thresholds": "SELECT to_jsonb(t) FROM public.agency_invoice_thresholds t WHERE agency_id = %s",
    "holds": "SELECT to_jsonb(t) FROM public.agency_for_cause_holds t WHERE agency_id = %s",
    "funds hold": "SELECT to_jsonb(public.agency_funds_hold(%s))",
    "portal access": "SELECT to_jsonb(public.agency_portal_access(%s))",
    "payout blocks": "SELECT to_jsonb(t) FROM public.payment_payout_block_rows() t WHERE %s::uuid IS NOT NULL",
    "agency": "SELECT to_jsonb(t) - 'classification' FROM public.agencies t WHERE id = %s",
}


def money(agency_id: str) -> dict:
    with fixture_db() as conn:
        return {k: sorted(str(r[0]) for r in conn.execute(sql, (agency_id,))) for k, sql in _MONEY.items()}


def test_classifying_changes_nothing_in_partnership_commission_invoices_holds_or_payouts(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "acl-money")
    adm = classifier(portal, "acl-money-adm")
    eligible(agency_id, aff, 9000)
    eligible(agency_id, aff, 4000, "on_hold")
    assert threshold(portal, agency_id, 1000).is_success
    assert submit(b, headers, claim(upload(portal, b, headers), 5000, "ACL-1")).status_code == 201
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.agency_for_cause_holds (agency_id, affiliation_id, opened_by, note) "
                     "VALUES (%s, %s, 'owner', 'a hold on one partnership')", (agency_id, aff))
    before, seen = money(agency_id), balance(b)
    assert all(before[k] for k in ("affiliations", "accruals", "invoices", "holds", "eligibility", "invoice balance",
                                   "held commission", "invoice thresholds"))  # the comparison is not empty
    for value in ("test", "real", "test"):
        assert classify(adm, agency_id, value).status_code == 200
        assert money(agency_id) == before and balance(b) == seen, value


def test_no_other_database_function_or_view_reads_the_classification(portal):  # noqa: F811
    with fixture_db() as conn:
        readers = {r[0] for r in conn.execute(
            "SELECT proname FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND prosrc ~ 'agenc' "
            "AND prosrc ~ '\\mclassification\\M'")}
        views = conn.execute("SELECT count(*) FROM pg_views WHERE schemaname = 'public' AND definition ~ 'agenc' "
                             "AND definition ~ '\\mclassification\\M'").fetchone()[0]
    # 9021: the platform report prints real, test and unclassified figures apart (owner, 2026-12-23)
    assert readers == {"agency_classify", "report_build_platform"} and views == 0


def test_the_agency_portal_never_shows_the_mark(portal):  # noqa: F811
    b, headers, agency_id, _ = partner(portal, "acl-unseen")
    adm = classifier(portal, "acl-unseen-adm")
    assert classify(adm, agency_id, "test").status_code == 200
    walked = [p for m, p in _routes(portal, lambda p: p.startswith("/api/v1/agency")) if m == "GET"]
    answered = [r for r in (b.get(p, headers=AGENCY) for p in walked) if r.status_code == 200]
    assert len(answered) >= 3 and not any("classification" in r.text for r in answered)


def test_the_creators_view_of_its_agency_never_shows_the_mark(portal):  # noqa: F811
    aff, sid = affiliation(portal, "acl-cview")
    with fixture_db() as conn:
        agency_id = conn.execute("SELECT agency_id::text FROM public.agency_affiliations WHERE id = %s", (aff,)).fetchone()[0]
    b, adm = creator(portal, "acl-cview", sid), classifier(portal, "acl-cview-adm")
    before = view(b, "acl-cview")  # exactly the four permitted fields
    for value in ("test", "real"):
        assert classify(adm, agency_id, value).status_code == 200
        assert view(b, "acl-cview") == before and "classif" not in b.get(url("acl-cview")).text


def figures() -> dict:
    async def read():
        repo = PublicRepository(factory())
        return {**await repo.platform_metrics(), **await repo.showcase_metrics()}
    return run(read())


def test_the_public_figures_leave_out_creators_of_any_agency_not_marked_real(portal):  # noqa: F811
    """No mark and 'test' are both left out; a creator without an agency, or whose partnership was refused, counts; an
    ended partnership still excludes (its donations were made as a test)."""
    before = figures()

    def grown() -> int:
        """How many of the creators below are counted; the five figures must agree."""
        now = figures()
        (n,) = {now[k] - before[k] for k in before}
        return n

    def add(signup: str | None, slug: str) -> None:
        sid = make_streamer(slug)
        mark_creators([sid], "real")  # 0110: the creator itself counts, so the agency decides here
        make_donation(sid, 100, payment="success", moderation="approved")
        if signup:
            with fixture_db() as conn:
                conn.execute("UPDATE public.user_signups SET email_confirmed_at = now(), review_status = 'approved', "
                             "streamer_id = %s WHERE id = %s", (sid, signup))

    def signup_of(aff: str) -> str:
        with fixture_db() as conn:
            return conn.execute("SELECT signup_id::text FROM public.agency_affiliations WHERE id = %s",
                                (aff,)).fetchone()[0]

    add(None, "authtest-acl-solo")
    assert grown() == 1
    b, headers, agency_id, aff = partner(portal, "acl-fig")
    add(signup_of(aff), "authtest-acl-member")
    assert grown() == 1  # not classified
    adm = classifier(portal, "acl-fig-adm")
    boss, h, _ = adm
    assert classify(adm, agency_id, "test").status_code == 200 and grown() == 1
    assert classify(adm, agency_id, "real").status_code == 200 and grown() == 2
    assert classify(adm, agency_id, "test").status_code == 200 and grown() == 1

    _, token = invite(b, headers, "acl-fig-c2" + DOMAIN)
    _, refused = redeem(token, application("acl-fig-c2", mobile=_mobile("acl-fig2")))
    add(signup_of(refused), "authtest-acl-refused")
    assert grown() == 1
    with fixture_db() as conn:
        conn.execute("UPDATE public.agency_affiliations SET state = 'refused' WHERE id = %s", (refused,))
    assert grown() == 2
    assert boss.post(f"/api/v1/admin/agency-affiliations/{aff}/terminate",
                    json={"cause": "admin_decision", "note": "ended"}, headers=h).is_success
    assert grown() == 2
