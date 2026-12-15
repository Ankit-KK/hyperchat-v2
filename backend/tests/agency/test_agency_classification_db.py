"""Partner Program (migration 0108): an admin marks an agency real or test; only the public figures read it. Real app,
scratch database, synthetic rows."""

import psycopg
import pytest

from app.public.repository import PublicRepository
from tests.agency.test_agency_commission_rates_db import _mobile, admin, admin_id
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
from tests.alerts.test_alerts_db import run
from tests.integration import DOMAIN, db, fixture_db, make_donation, make_streamer, new_browser, requires_db, signed_in
from tests.jobs.test_jobs_db import factory

pytestmark = requires_db
AG = "/api/v1/admin/agencies"
REFUSED = psycopg.errors.InsufficientPrivilege


def classify(b, headers, agency_id: str, value: str, reason: str = "contract on file"):
    return b.post(f"{AG}/{agency_id}/classification", json={"classification": value, "reason": reason}, headers=headers)


def events(agency_id: str) -> list[tuple]:
    with db() as conn:  # as hyperchat_app: it may read the history
        return conn.execute("SELECT previous, classification, reason FROM public.agency_classification_events "
                            "WHERE agency_id = %s ORDER BY created_at", (agency_id,)).fetchall()


def test_an_agency_starts_unclassified_and_every_change_is_recorded(portal):  # noqa: F811
    _, _, agency_id = owner(portal, "acl-mark")
    b, h = admin(portal, "acl-mark-adm")
    assert b.get(f"{AG}/{agency_id}").json()["agency"]["classification"] is None  # approval chose nothing
    assert classify(b, h, agency_id, "test", "our own demo agency").json()["agency"]["classification"] == "test"
    again = classify(b, h, agency_id, "test")
    assert (again.status_code, again.json()["error"]) == (409, "The agency already has this classification")
    assert b.post(f"{AG}/{agency_id}/close", json={"cause": "agency_request", "note": "done"}, headers=h).is_success
    assert classify(b, h, agency_id, "real", " wrong mark ").json()["agency"]["classification"] == "real"  # closed, too
    assert events(agency_id) == [(None, "test", "our own demo agency"), ("test", "real", "wrong mark")]
    listed = {a["id"]: a["classification"] for a in b.get(AG, params={"limit": 200}).json()["agencies"]}
    assert listed[agency_id] == "real"
    for body in ({"classification": "unclassified", "reason": "x"}, {"classification": None, "reason": "x"},
                 {"classification": "test"}, {"classification": "test", "reason": " "}):
        assert b.post(f"{AG}/{agency_id}/classification", json=body, headers=h).status_code in (400, 422), body
    assert classify(b, h, "00000000-0000-4000-8000-000000000000", "real").status_code == 404
    assert len(events(agency_id)) == 2


def test_only_an_admin_with_the_matching_grant_classifies_and_nothing_else_writes(portal):  # noqa: F811
    from tests.onboarding.conftest import set_enforcement
    agency_browser, agency_headers, agency_id = owner(portal, "acl-auth")
    creator = new_browser(portal)
    creator_headers = signed_in(creator, "acl-auth-creator" + DOMAIN)
    assert classify(agency_browser, agency_headers, agency_id, "real").status_code == 401
    assert classify(creator, creator_headers, agency_id, "real").status_code == 403
    b, h = admin(portal, "acl-auth-adm")
    actor, plain = admin_id("acl-auth-adm"), admin_id("acl-auth-creator")
    sql = "SELECT public.agency_classify(%s, %s, 'real', 'a reason')"
    with db() as conn:
        assert conn.execute(sql, (agency_id, plain)).fetchone()[0] == "not_authorized"
    set_enforcement("active")
    try:
        assert classify(b, h, agency_id, "real").status_code in (401, 403)
        with pytest.raises(REFUSED), db() as conn:  # the definer itself demands the grant
            conn.execute(sql, (agency_id, actor))
    finally:
        set_enforcement("draft")
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth"):
        for stmt in ("UPDATE public.agencies SET classification = 'real'",
                     "DELETE FROM public.agency_classification_events",
                     "INSERT INTO public.agency_classification_events (agency_id, classification, actor_user_id, reason) "
                     f"VALUES ('{agency_id}', 'real', '{actor}', 'forged')"):
            with db(role) as conn, pytest.raises(REFUSED):
                conn.execute(stmt)
    for role in ("hyperchat_worker", "hyperchat_auth", "hyperchat_readonly"):
        with db(role) as conn, pytest.raises(REFUSED):
            conn.execute(sql, (agency_id, actor))
    assert events(agency_id) == []
    assert classify(b, h, agency_id, "real").status_code == 200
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
    adm, h = admin(portal, "acl-money-adm")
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
        assert classify(adm, h, agency_id, value).status_code == 200
        assert money(agency_id) == before and balance(b) == seen, value


def test_no_other_database_function_or_view_reads_the_classification(portal):  # noqa: F811
    with fixture_db() as conn:
        readers = {r[0] for r in conn.execute(
            "SELECT proname FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND prosrc ~ 'agenc' "
            "AND prosrc ~ '\\mclassification\\M'")}
        views = conn.execute("SELECT count(*) FROM pg_views WHERE schemaname = 'public' AND definition ~ 'agenc' "
                             "AND definition ~ '\\mclassification\\M'").fetchone()[0]
    assert readers == {"agency_classify"} and views == 0


def test_the_agency_portal_never_shows_the_mark(portal):  # noqa: F811
    b, headers, agency_id, _ = partner(portal, "acl-unseen")
    adm, h = admin(portal, "acl-unseen-adm")
    assert classify(adm, h, agency_id, "test").status_code == 200
    walked = [p for m, p in _routes(portal, lambda p: p.startswith("/api/v1/agency")) if m == "GET"]
    answered = [r for r in (b.get(p, headers=AGENCY) for p in walked) if r.status_code == 200]
    assert len(answered) >= 3 and not any("classification" in r.text for r in answered)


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

    def creator(signup: str | None, slug: str) -> None:
        sid = make_streamer(slug)
        make_donation(sid, 100, payment="success", moderation="approved")
        if signup:
            with fixture_db() as conn:
                conn.execute("UPDATE public.user_signups SET email_confirmed_at = now(), review_status = 'approved', "
                             "streamer_id = %s WHERE id = %s", (sid, signup))

    def signup_of(aff: str) -> str:
        with fixture_db() as conn:
            return conn.execute("SELECT signup_id::text FROM public.agency_affiliations WHERE id = %s",
                                (aff,)).fetchone()[0]

    creator(None, "authtest-acl-solo")
    assert grown() == 1
    b, headers, agency_id, aff = partner(portal, "acl-fig")
    creator(signup_of(aff), "authtest-acl-member")
    assert grown() == 1  # not classified
    adm, h = admin(portal, "acl-fig-adm")
    assert classify(adm, h, agency_id, "test").status_code == 200 and grown() == 1
    assert classify(adm, h, agency_id, "real").status_code == 200 and grown() == 2
    assert classify(adm, h, agency_id, "test").status_code == 200 and grown() == 1

    _, token = invite(b, headers, "acl-fig-c2" + DOMAIN)
    _, refused = redeem(token, application("acl-fig-c2", mobile=_mobile("acl-fig2")))
    creator(signup_of(refused), "authtest-acl-refused")
    assert grown() == 1
    with fixture_db() as conn:
        conn.execute("UPDATE public.agency_affiliations SET state = 'refused' WHERE id = %s", (refused,))
    assert grown() == 2
    assert adm.post(f"/api/v1/admin/agency-affiliations/{aff}/terminate",
                    json={"cause": "admin_decision", "note": "ended"}, headers=h).is_success
    assert grown() == 2
