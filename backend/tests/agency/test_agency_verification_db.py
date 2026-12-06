"""Partner Program G7 (9002): agency verification with revocation, and creator affiliation activation, fail-closed.

Covered: nothing is verifiable while the agency's country is not enabled (9001); a country's required fields; masked
details only (a stray key such as a full account number refuses the call); the newest event decides, for the agency's
current country; a revocation stops invoice approval at once; activation refuses until the creator is onboarded with
approved KYC and no payout hold and the identity verdict (a seam, 'unavailable') says 'none'; a 'match' refuses the
affiliation; the transition guard; grants. The seam and the country rows are replaced TEST-ONLY, as the owner."""

import psycopg
import pytest

from tests.agency.test_agency_commission_rates_db import admin, affiliation
from tests.agency.test_agency_invoicing_db import ADMIN_INV, claim, eligible, partner, store, submit, threshold, \
    upload  # noqa: F401 (store: the fixture)
from tests.agency.test_agency_payout_countries_db import _forget_countries, availability, country, relocate  # noqa: F401
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (portal: the fixture)
from tests.integration import DOMAIN, db, fixture_db, make_user, requires_db, update_streamer
from tests.kyc.test_enforcement_db import verify as kyc_session
from tests.kyc.test_kyc_db import configure, unconfigure

pytestmark = requires_db
AG = "/api/v1/admin/agencies"
AFF = "/api/v1/admin/agency-affiliations"
FIELDS = {"legal_name": "Northwind Talent LLP", "registered_address": "1 MG Road, Bengaluru",
          "payout_method": "bank_transfer", "account_last4": "4321", "bank_code": "HDFC0001234",
          "tax_id_type": "GSTIN", "tax_id": "29ABCDE1234F1Z5"}
EVIDENCE = {"documents": ["kyb-cert.pdf"], "reviewer_note": "matched registry"}


def record(a, h, agency_id: str, action: str = "verify", fields: dict | None = None, reason: str | None = None):
    return a.post(f"{AG}/{agency_id}/verification", headers=h, json={
        "action": action, "fields": FIELDS if fields is None else fields, "evidence": EVIDENCE, "reason": reason})


def seam(verdict: str) -> None:
    """TEST-ONLY: what OD-P9's identity check (0082) would answer. Restored to 'unavailable' by the tests."""
    with fixture_db() as conn:
        conn.execute("CREATE OR REPLACE FUNCTION public.agency_identity_verdict(p_signup uuid) RETURNS text "
                     f"LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$ SELECT '{verdict}'::text $$")


def test_nothing_is_verifiable_while_the_country_is_not_enabled(portal):  # noqa: F811
    _, _, agency_id, _ = partner(portal, "aver-off")
    a, h = admin(portal, "aver-off-root")
    r = record(a, h, agency_id)
    assert (r.status_code, r.json()["code"]) == (409, "country_not_enabled")
    view = a.get(f"{AG}/{agency_id}/verification", headers=h).json()
    assert view == {"verified": False, "events": [],
                    "payouts": {"available": False, "reason": "country_not_enabled", "currencies": []}}


def test_required_fields_masked_details_and_the_newest_event_decides(portal):  # noqa: F811
    _, _, agency_id, _ = partner(portal, "aver-flow")
    relocate(agency_id, "XD")
    country("XD", True, ("INR",), {"tax_id": True, "payout_method": ["bank_transfer"]})
    a, h = admin(portal, "aver-flow-root")
    missing = {k: v for k, v in FIELDS.items() if k != "tax_id"}
    assert record(a, h, agency_id, fields=missing).json()["code"] == "missing_required_field"
    assert record(a, h, agency_id, fields={**FIELDS, "payout_method": "wire"}).json()["code"] == "missing_required_field"
    r = record(a, h, agency_id, fields={**FIELDS, "account_number": "123456789012"})  # never a full account number
    assert (r.status_code, r.json()["code"]) == (400, "bad_request")
    assert record(a, h, agency_id, fields={**FIELDS, "account_last4": "12345"}).json()["code"] == "bad_request"
    assert availability(agency_id) == (False, "unverified", ["INR"])
    r = record(a, h, agency_id)
    assert r.status_code == 201 and r.json()["verified"] is True, r.text
    assert r.json()["events"][0]["account_last4"] == "4321" and "evidence" not in r.json()["events"][0]
    assert availability(agency_id) == (True, "ok", ["INR"])
    assert record(a, h, agency_id, action="revoke").json()["code"] == "reason_required"
    r = record(a, h, agency_id, action="revoke", reason="bank details changed")
    assert r.status_code == 201 and r.json()["verified"] is False and [e["action"] for e in r.json()["events"]] == [
        "revoked", "verified"]
    assert availability(agency_id) == (False, "unverified", ["INR"])
    assert record(a, h, agency_id, action="revoke", reason="again").json()["code"] == "not_verified"
    assert record(a, h, agency_id).json()["verified"] is True  # a new verification
    relocate(agency_id, "XE")  # a verification holds only for the country it was made in
    assert a.get(f"{AG}/{agency_id}/verification", headers=h).json()["verified"] is False
    country("XE", True, ("INR",), {"iban": True})  # a required field the schema does not know
    assert record(a, h, agency_id).json()["code"] == "country_misconfigured"
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency_id,))
    assert record(a, h, agency_id).json()["code"] == "agency_inactive"


def test_a_revocation_stops_approval_at_once(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "aver-approve")
    relocate(agency_id, "XF")
    country("XF", True, ("INR",))
    eligible(agency_id, aff, 10000)
    assert threshold(portal, agency_id, 1000).status_code == 201
    invoice = submit(b, headers, claim(upload(portal, b, headers), 3000, "V-1")).json()["id"]
    with fixture_db() as conn:  # TEST-ONLY: what the document validator records (D2)
        conn.execute("UPDATE public.agency_invoices SET document_state = 'clean' WHERE id = %s", (invoice,))
    a, h = admin(portal, "aver-approve-root")
    decide = lambda action: a.post(f"{ADMIN_INV}/{invoice}/decision", json={"action": action}, headers=h)  # noqa: E731
    assert decide("review").json()["state"] == "under_review"
    assert record(a, h, agency_id).status_code == 201
    assert record(a, h, agency_id, action="revoke", reason="sanctions hit").status_code == 201
    assert decide("approve").json()["error"].startswith("The agency's identity")
    assert record(a, h, agency_id).status_code == 201
    assert decide("approve").json()["state"] == "approved"


def test_activation_refuses_until_every_check_passes(portal):  # noqa: F811
    aff, streamer = affiliation(portal, "aver-act")
    a, h = admin(portal, "aver-act-root")
    activate = lambda f: a.post(f"{AFF}/{f}/activate", headers=h)  # noqa: E731
    code = lambda f: activate(f).json()["code"]  # noqa: E731
    assert code(aff) == "creator_not_onboarded"  # the creator has no owner account yet
    uid = make_user("aver-act-u" + DOMAIN)
    update_streamer(streamer, user_id=uid)
    try:
        configure()
        assert code(aff) == "kyc_not_approved"
        kyc_session(uid)
        with fixture_db() as conn:
            hold = conn.execute("INSERT INTO public.kyc_payout_holds (user_id, reason) VALUES (%s, 'non_pan_kyc') "
                                "RETURNING id", (uid,)).fetchone()[0]
        assert code(aff) == "kyc_payout_hold"
        with fixture_db() as conn:
            conn.execute("UPDATE public.kyc_payout_holds SET cleared_at = now(), cleared_reason = 'pan_verified' "
                         "WHERE id = %s", (hold,))
        r = activate(aff)
        assert (r.status_code, r.json()["code"]) == (409, "identity_check_unavailable")  # the seam: fail closed
        seam("ambiguous")
        assert code(aff) == "identity_ambiguous"
        seam("none")
        r = activate(aff)
        assert r.status_code == 200 and r.json()["affiliation"]["state"] == "active", r.text
        assert r.json()["affiliation"]["activated_at"] and r.json()["affiliation"]["activated_by"]
        assert code(aff) == "invalid_state"
        with fixture_db() as conn:  # the guard: only termination follows, the activation never changes
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("UPDATE public.agency_affiliations SET state = 'pending_identity' WHERE id = %s", (aff,))
        with fixture_db() as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("UPDATE public.agency_affiliations SET activated_at = now() - interval '1 day' "
                             "WHERE id = %s", (aff,))
        assert "active" in a.get(f"{AFF}?state=active", headers=h).text
    finally:
        seam("unavailable")
        unconfigure()


def test_a_match_refuses_and_nothing_else_activates(portal):  # noqa: F811
    aff, streamer = affiliation(portal, "aver-match")
    uid = make_user("aver-match-u" + DOMAIN)
    update_streamer(streamer, user_id=uid)
    a, h = admin(portal, "aver-match-root")
    try:
        configure()
        kyc_session(uid)
        seam("match")
        r = a.post(f"{AFF}/{aff}/activate", headers=h)
        assert (r.status_code, r.json()["code"]) == (409, "identity_match")
        assert a.get(f"{AFF}/{aff}", headers=h).json()["affiliation"]["state"] == "refused"  # committed
        with fixture_db() as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):  # never inserted active (the guard runs first)
                conn.execute("INSERT INTO public.agency_affiliations (state, activated_at) VALUES ('active', now())")
    finally:
        seam("unavailable")
        unconfigure()


def test_runtime_roles_cannot_write_or_read_the_evidence(portal):  # noqa: F811
    _, _, agency_id, aff = partner(portal, "aver-grants")
    with db() as conn:
        assert conn.execute("SELECT count(account_last4) FROM public.agency_payee_verifications").fetchone()
        for sql, args in (("SELECT evidence FROM public.agency_payee_verifications", ()),
                          ("SELECT public.agency_verified(%s)", (agency_id,)),
                          ("SELECT public.agency_identity_verdict(gen_random_uuid())", ()),
                          ("UPDATE public.agency_affiliations SET state = 'active' WHERE id = %s", (aff,))):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql, args)
    with db("hyperchat_worker") as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("SELECT * FROM public.agency_affiliation_activate(%s, gen_random_uuid())", (aff,))
