"""Partner Program (0074): agency invoicing, fail-closed. Nothing writes eligibility (no funds-control reconciler), a
clean document (D2's scanner is tested in test_invoice_scan_db.py) or a payee verification (G7) yet: these tests write them as the owner, TEST-ONLY
fixtures, to exercise the reservation arithmetic and the review machine behind those placeholders.

Covered: nothing is submittable by default; threshold, over-limit (with the maximum eligible amount), duplicates and
Idempotency-Key; the reservation released exactly once by rejection and invalidation; review held on an unvalidated
document, approval on an unverified or suspended agency; no `paid` state; concurrent submissions never overspend; a
reversal after a reservation (negative balance) refuses and is flagged; agency isolation; grants; the private store."""

import hashlib
import threading
import uuid
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest

from tests.agency.test_agency_invitations_db import application, invite, redeem
from tests.agency.test_agency_portal_db import AGENCY, owner, portal  # noqa: F401 (portal: the fixture)
from tests.agency.test_agency_commission_rates_db import _mobile, admin
from app.storage.memory import InMemoryObjectStore
from tests.integration import DOMAIN, db, fixture_db, make_user, requires_db

pytestmark = requires_db
INV = "/api/v1/agency/invoices"
ADMIN_INV = "/api/v1/admin/agency-invoices"
AG = "/api/v1/admin/agencies"
PDF = b"%PDF-1.7\n" + b"0" * 200


def partner(app, local: str) -> tuple:
    """An agency owner's browser and headers, the agency id and one (pending_identity) affiliation."""
    b, headers, agency_id = owner(app, local)
    _, token = invite(b, headers, local + "-c" + DOMAIN)
    _, aff = redeem(token, application(local + "-c", mobile=_mobile(local)))
    return b, headers, agency_id, aff


def eligible(agency_id: str, aff: str, minor: int, state: str = "accrued", currency: str = "INR") -> str:
    """TEST-ONLY: an accrual (posted as the owner, not through the poster) marked invoice-eligible, as the future
    funds-control reconciler would. Returns its donation id."""
    did = str(uuid.uuid4())
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.agency_commission_accruals (donation_id, affiliation_id, agency_id, streamer_id, "
                     "currency, rate_bp, fee_bp, applied_bp, amount_minor, amount_inr_paise, state, hold_reason, "
                     "ledger_entry_id) VALUES (%s, %s, %s, gen_random_uuid(), %s, 300, 1100, 300, %s, %s, %s, %s, "
                     "(SELECT COALESCE(max(ledger_entry_id), 0) + 900000000 FROM public.agency_commission_accruals))",
                     (did, aff, agency_id, currency, minor, minor, state,
                      None if state == "accrued" else "affiliation_not_active"))
        conn.execute("INSERT INTO public.agency_commission_eligibility (donation_id, evidence, recorded_by) "
                     "VALUES (%s, '{\"fixture\": true}', 'test')", (did,))
    return did


def threshold(app, agency_id: str, minimum: int, currency: str = "INR"):
    b, h = admin(app, f"ainv-th-{agency_id[:8]}")
    return b.post(f"{AG}/{agency_id}/invoice-thresholds",
                  json={"currency": currency, "minimum_minor": minimum, "reason": "negotiated"}, headers=h)


def upload(app, b, headers) -> tuple[str, str]:
    """A PDF uploaded to the private store's quarantine prefix: (document id, its SHA-256)."""
    data = PDF + uuid.uuid4().hex.encode()
    r = b.post(f"{INV}/documents", json={"size": len(data)}, headers=headers)
    assert r.status_code == 201, r.text
    store = app.app_state.invoice_store
    key = r.json()["upload_url"].split("/private/", 1)[1].split("?", 1)[0]
    assert store.client_put(key, data, "application/pdf") == 200
    return r.json()["document_id"], hashlib.sha256(data).hexdigest()


def claim(document: tuple[str, str], amount: int, number: str, currency: str = "INR") -> dict:
    return {"document_id": document[0], "document_sha256": document[1], "currency": currency, "amount_minor": amount,
            "invoice_number": number, "invoice_date": date.today().isoformat(), "legal_name": "Northwind Talent LLP",
            "tax_id": "29ABCDE1234F1Z5", "billing_address": "1 MG Road, Bengaluru"}


def submit(b, headers, body: dict, key: str | None = None):
    return b.post(INV, json=body, headers={**headers, "Idempotency-Key": key or uuid.uuid4().hex})


def balance(b, currency: str = "INR") -> dict:
    rows = [r for r in b.get(INV, headers=AGENCY).json()["balance"] if r["currency"] == currency]
    return rows[0] if rows else {}


@pytest.fixture
def store(portal):  # noqa: F811
    portal.app_state.invoice_store = InMemoryObjectStore(private=True)
    yield portal.app_state.invoice_store
    portal.app_state.invoice_store = None


def test_nothing_is_submittable_by_default(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "ainv-default")
    assert b.get(INV, headers=AGENCY).json() == {"balance": [], "invoices": []}
    doc = upload(portal, b, headers)
    r = submit(b, headers, claim(doc, 100, "INV-1"))
    assert (r.status_code, r.json()["code"]) == (409, "no_threshold")
    assert threshold(portal, agency_id, 5000).status_code == 201
    eligible(agency_id, aff, 9000, state="on_hold")  # OD-P4: a held accrual never counts, eligible or not
    r = submit(b, headers, claim(doc, 100, "INV-1"))
    assert (r.status_code, r.json()["code"], r.json()["maximum_eligible_minor"]) == (422, "below_threshold", 0)
    assert balance(b) == {"currency": "INR", "eligible_minor": 0, "reserved_minor": 0, "available_minor": 0,
                          "threshold_minor": 5000}
    portal.app_state.invoice_store = None  # no private store configured: 503, never the public media store
    assert b.post(f"{INV}/documents", json={"size": 100}, headers=headers).status_code == 503
    assert submit(b, headers, claim(doc, 100, "INV-1")).status_code == 503


def test_reservation_limits_duplicates_idempotency_and_release(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "ainv-reserve")
    eligible(agency_id, aff, 10000)
    assert threshold(portal, agency_id, 5000).status_code == 201
    doc = upload(portal, b, headers)
    r = submit(b, headers, claim(doc, 12000, "INV-1"))
    assert (r.status_code, r.json()["code"], r.json()["maximum_eligible_minor"]) == (422, "over_limit", 10000)
    key = uuid.uuid4().hex
    first = submit(b, headers, claim(doc, 6000, "INV-1"), key)
    assert first.status_code == 201 and first.json()["result"] == "submitted", first.text
    again = submit(b, headers, claim(doc, 6000, "INV-1"), key)
    assert again.json() == {"id": first.json()["id"], "result": "replayed"}
    assert submit(b, headers, claim(doc, 5000, "INV-1"), key).json()["code"] == "idempotency_conflict"
    assert balance(b)["reserved_minor"] == 6000 and balance(b)["available_minor"] == 4000
    other = upload(portal, b, headers)
    r = submit(b, headers, claim(other, 4000, "INV-2"))
    assert (r.json()["code"], r.json()["maximum_eligible_minor"]) == ("below_threshold", 4000)
    missing = (str(uuid.uuid4()), "0" * 64)
    assert submit(b, headers, claim(missing, 100, "INV-3")).json()["error"].startswith("Upload the PDF first")

    a, h = admin(portal, "ainv-reserve-root")
    invoice = first.json()["id"]
    decide = lambda action, reason=None: a.post(f"{ADMIN_INV}/{invoice}/decision",  # noqa: E731
                                                json={"action": action, "reason": reason}, headers=h)
    assert decide("review").json()["error"].startswith("The document has not passed validation")  # D2
    assert b.get(f"{INV}/{invoice}/document", headers=AGENCY).status_code == 409  # quarantined: never served
    assert decide("reject").status_code == 400  # a reason is required
    assert decide("reject", "amount does not match the statement").json() == {"id": invoice, "state": "rejected"}
    assert balance(b)["reserved_minor"] == 0 and balance(b)["available_minor"] == 10000  # released
    assert decide("reject", "again").status_code == 409  # released exactly once
    with db("hyperchat_readonly") as conn:
        assert conn.execute("SELECT action FROM public.agency_invoice_events WHERE invoice_id = %s ORDER BY id",
                            (invoice,)).fetchall() == [("submitted",), ("rejected",)]


def test_review_approval_invalidation_and_no_paid_state(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "ainv-review")
    eligible(agency_id, aff, 10000)
    assert threshold(portal, agency_id, 1000).status_code == 201
    invoice = submit(b, headers, claim(upload(portal, b, headers), 7000, "R-1")).json()["id"]
    a, h = admin(portal, "ainv-review-root")
    decide = lambda action, reason=None: a.post(f"{ADMIN_INV}/{invoice}/decision",  # noqa: E731
                                                json={"action": action, "reason": reason}, headers=h)
    assert decide("approve").json()["error"].startswith("This invoice cannot take")  # submitted -> approved: never
    with fixture_db() as conn:  # TEST-ONLY: what a document validator would record (D2)
        conn.execute("UPDATE public.agency_invoices SET document_state = 'clean' WHERE id = %s", (invoice,))
    assert decide("review").json()["state"] == "under_review"
    assert decide("approve").json()["error"].startswith("The agency's identity")  # G7: nothing verified yet
    with fixture_db() as conn:  # TEST-ONLY: a payee verification (G7)
        conn.execute("INSERT INTO public.agency_payee_verifications (agency_id, evidence, verified_by, country_code, "
                     "legal_name, registered_address, payout_method, account_last4, bank_code) SELECT g.id, "
                     "'{\"fixture\": true}', %s, g.country_code, 'Northwind Talent LLP', '1 MG Road', 'bank_transfer', "
                     "'1234', 'HDFC0001234' FROM public.agencies g WHERE g.id = %s",
                     (make_user("ainv-ver" + DOMAIN, role="admin"), agency_id))
        conn.execute("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency_id,))
    assert decide("approve").json()["error"].startswith("The agency is suspended")  # payments held
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'active' WHERE id = %s", (agency_id,))
    assert decide("approve").json()["state"] == "approved"
    assert balance(b)["reserved_minor"] == 7000  # approved keeps the reservation: no payment exists to consume it
    link = b.get(f"{INV}/{invoice}/document", headers=AGENCY).json()
    assert link["expires_in"] == 60 and "attachment" in link["url"]
    with fixture_db() as conn:  # OD-P7: there is no paid state, in the CHECK or the transition guard
        assert "paid" not in conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = "
                                          "'public.agency_invoices'::regclass AND conname = 'agency_invoices_state_check'"
                                          ).fetchone()[0]
        with pytest.raises((psycopg.errors.CheckViolation, psycopg.errors.InsufficientPrivilege)):
            conn.execute("UPDATE public.agency_invoices SET state = 'paid' WHERE id = %s", (invoice,))
    with fixture_db() as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):  # the claim never changes, even for the owner
            conn.execute("UPDATE public.agency_invoices SET amount_minor = 1 WHERE id = %s", (invoice,))
    with fixture_db() as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM public.agency_invoices WHERE id = %s", (invoice,))
    assert decide("invalidate").status_code == 400
    assert decide("invalidate", "issued in error").json()["state"] == "invalidated"
    assert balance(b)["reserved_minor"] == 0


def test_concurrent_submissions_never_reserve_the_same_earnings_twice(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "ainv-race")
    eligible(agency_id, aff, 10000)
    assert threshold(portal, agency_id, 1000).status_code == 201
    with fixture_db() as conn:
        account = conn.execute("SELECT id FROM public.agency_accounts WHERE agency_id = %s", (agency_id,)).fetchone()[0]
    sql = ("SELECT o_result FROM public.agency_invoice_submit(%s, %s, gen_random_uuid(), 'INR', 6000, %s, "
           "current_date, 'Legal', NULL, 'Address', %s, 100, %s, %s)")
    args = lambda n: (agency_id, account, f"RACE-{n}", hashlib.sha256(n.encode()).hexdigest(),  # noqa: E731
                      f"race-key-{n}", hashlib.sha256(n.encode()).hexdigest())
    results = {}
    first = db()
    first.execute("BEGIN")
    results["a"] = first.execute(sql, args("a")).fetchone()[0]  # holds the per-agency lock until commit

    def second():
        with db() as conn:
            results["b"] = conn.execute(sql, args("b")).fetchone()[0]
    t = threading.Thread(target=second)
    t.start()
    t.join(1.0)
    assert t.is_alive()  # blocked on the agency's lock, not reading a stale balance
    first.execute("COMMIT")
    first.close()
    t.join(10)
    assert results == {"a": "submitted", "b": "over_limit"}
    assert balance(b)["reserved_minor"] == 6000


def test_a_reversal_after_a_reservation_refuses_and_is_flagged(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "ainv-negative")
    did = eligible(agency_id, aff, 10000)
    assert threshold(portal, agency_id, 1000).status_code == 201
    assert submit(b, headers, claim(upload(portal, b, headers), 8000, "N-1")).status_code == 201
    with fixture_db() as conn:  # TEST-ONLY: a commission reversal of 5000 after the reservation (as the poster writes)
        conn.execute("INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, "
                     "amount_minor, amount_inr_paise, provider, account, provider_payment_id, source_version, "
                     "reversed_target_minor, agreement_id, rate_bp, rule_digest) VALUES "
                     "(%s, gen_random_uuid(), 'component_reversal', 'commission', 'INR', 5000, 5000, 'razorpay', "
                     "'primary', 'pay_TESTinvoicing', 1, 0, %s, 300, md5('t'))", (did, aff))
    try:
        assert balance(b)["available_minor"] == -3000
        r = submit(b, headers, claim(upload(portal, b, headers), 100, "N-2"))
        assert (r.status_code, r.json()["code"]) == (409, "negative_balance")
        a, h = admin(portal, "ainv-negative-root")
        flagged = a.get(f"{ADMIN_INV}/negative-balances", headers=h).json()["agencies"]
        assert {"agency_id": agency_id, "currency": "INR", "eligible_minor": 5000, "reserved_minor": 8000,
                "available_minor": -3000} in flagged
    finally:
        with fixture_db() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER ledger_entries_append_only")
            conn.execute("DELETE FROM public.ledger_entries WHERE provider_payment_id = 'pay_TESTinvoicing'")
            conn.execute("ALTER TABLE public.ledger_entries ENABLE TRIGGER ledger_entries_append_only")


def test_suspension_isolation_and_grants(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "ainv-iso")
    eligible(agency_id, aff, 10000)
    assert threshold(portal, agency_id, 1000).status_code == 201
    invoice = submit(b, headers, claim(upload(portal, b, headers), 2000, "I-1")).json()["id"]
    late = upload(portal, b, headers)
    other, other_headers, _, _ = partner(portal, "ainv-iso-other")
    assert other.get(INV, headers=AGENCY).json()["invoices"] == []  # agency B never sees agency A's invoices
    assert other.get(f"{INV}/{invoice}/document", headers=AGENCY).status_code == 404
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency_id,))
    assert b.post(f"{INV}/documents", json={"size": 100}, headers=headers).status_code == 409
    r = submit(b, headers, claim(late, 100, "I-2"))
    assert (r.status_code, r.json()["code"]) == (409, "agency_inactive")
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'active' WHERE id = %s", (agency_id,))
    a, h = admin(portal, "ainv-iso-root")
    assert other.post(f"{AG}/{agency_id}/invoice-thresholds",
                      json={"currency": "INR", "minimum_minor": 1, "reason": "x"}, headers=other_headers).status_code == 401
    assert b.post(f"{ADMIN_INV}/{invoice}/decision", json={"action": "reject", "reason": "x"},
                  headers=headers).status_code == 401  # an agency never decides on its own invoice
    with db() as conn:  # the API role reads; every write goes through the definers
        for statement in ("INSERT INTO public.agency_commission_eligibility (donation_id, evidence, recorded_by) "
                          "VALUES (gen_random_uuid(), '{\"x\": 1}', 'app')",
                          "UPDATE public.agency_invoices SET state = 'rejected'",
                          "SELECT evidence FROM public.agency_payee_verifications"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)
    with db("hyperchat_readonly") as conn:
        assert conn.execute("SELECT count(*) FROM public.agency_invoices WHERE agency_id = %s",
                            (agency_id,)).fetchone()[0] == 1
    assert a.get(f"{AG}/{agency_id}/invoice-balance", headers=h).json()["balance"][0]["reserved_minor"] == 2000


def test_duplicates_bad_fields_and_the_server_side_document_hash(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "ainv-dup")
    eligible(agency_id, aff, 50000)
    assert threshold(portal, agency_id, 1000).status_code == 201
    doc = upload(portal, b, headers)
    assert submit(b, headers, claim(doc, 2000, "D-1")).status_code == 201
    other = upload(portal, b, headers)
    assert submit(b, headers, claim(other, 2000, "D-1")).json()["code"] == "duplicate_number"
    assert submit(b, headers, claim(doc, 2000, "D-2")).json()["code"] == "duplicate_document"
    for field, value in (("legal_name", "   "), ("billing_address", "  "), ("invoice_number", " "),
                         ("invoice_date", (date.today() + timedelta(days=5)).isoformat())):
        r = submit(b, headers, {**claim(other, 2000, "D-3"), field: value})
        assert (r.status_code, r.json()["code"]) == (400, "bad_request"), field  # refused, never a 500
    r = submit(b, headers, claim((other[0], "f" * 64), 2000, "D-3"))  # the client's hash is checked, not trusted
    assert (r.status_code, r.json()["error"]) == (400, "The uploaded document does not match document_sha256")
    r = b.post(f"{INV}/documents", json={"size": 9}, headers=headers)
    key = r.json()["upload_url"].split("/private/", 1)[1].split("?", 1)[0]
    assert store.client_put(key, b"<html>hi", "application/pdf") == 403  # signed for 9 bytes
    assert store.client_put(key, b"<html>hi!", "application/pdf") == 200
    r = submit(b, headers, claim((r.json()["document_id"], hashlib.sha256(b"<html>hi!").hexdigest()), 2000, "D-4"))
    assert (r.status_code, r.json()["error"]) == (400, "The document is not a PDF")
    assert balance(b)["reserved_minor"] == 2000


def test_a_submission_racing_the_closure_sees_it(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "ainv-closerace")
    eligible(agency_id, aff, 10000)
    assert threshold(portal, agency_id, 1000).status_code == 201
    admin(portal, "ainv-closerace-root")
    with fixture_db() as conn:
        actor = conn.execute("SELECT id FROM public.users WHERE email = %s",
                             ("ainv-closerace-root" + DOMAIN,)).fetchone()[0]
        account = conn.execute("SELECT id FROM public.agency_accounts WHERE agency_id = %s", (agency_id,)).fetchone()[0]
    result, done = {}, threading.Event()

    def racing():
        with db() as conn:
            result["value"] = conn.execute(
                "SELECT o_result FROM public.agency_invoice_submit(%s, %s, gen_random_uuid(), 'INR', 2000, 'C-1', "
                "current_date, 'Legal', NULL, 'Address', %s, 100, 'close-race-key', %s)",
                (agency_id, account, "a" * 64, "b" * 64)).fetchone()[0]
        done.set()
    with db() as conn:
        conn.execute("BEGIN")
        # for cause: 0080 leaves a closure not for cause a restricted portal that may still submit (OD-P5)
        assert conn.execute("SELECT public.agency_close(%s, %s, 'for_cause', 'race')",
                            (agency_id, actor)).fetchone()[0] == "closed"
        worker = threading.Thread(target=racing)
        worker.start()
        assert not done.wait(1.5), "the submission did not wait for the closure"
        conn.execute("COMMIT")
    worker.join(10)
    assert result == {"value": "agency_inactive"}


def test_enforced_step_up_needs_a_grant_for_thresholds_and_decisions(portal, store):  # noqa: F811
    from tests.onboarding.conftest import set_enforcement
    b, headers, agency_id, aff = partner(portal, "ainv-su")
    eligible(agency_id, aff, 10000)
    assert threshold(portal, agency_id, 1000).status_code == 201
    invoice = submit(b, headers, claim(upload(portal, b, headers), 2000, "S-1")).json()["id"]
    a, h = admin(portal, "ainv-su-root")
    with fixture_db() as conn:
        actor = conn.execute("SELECT id FROM public.users WHERE email = %s", ("ainv-su-root" + DOMAIN,)).fetchone()[0]
    set_enforcement("active")
    try:
        assert a.post(f"{AG}/{agency_id}/invoice-thresholds",
                      json={"currency": "INR", "minimum_minor": 1, "reason": "x"}, headers=h).status_code == 403
        assert a.post(f"{ADMIN_INV}/{invoice}/decision", json={"action": "reject", "reason": "x"},
                      headers=h).status_code == 403
        for sql, args in (("SELECT * FROM public.agency_invoice_threshold_set(%s, %s, 'INR', 1, 'x')", (agency_id, actor)),
                          ("SELECT * FROM public.agency_invoice_decide(%s, %s, 'reject', 'x')", (invoice, actor))):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), db() as conn:  # the definer demands the grant
                conn.execute(sql, args)
    finally:
        set_enforcement("draft")
    assert balance(b)["threshold_minor"] == 1000 and balance(b)["reserved_minor"] == 2000  # nothing changed


def test_the_admin_list_pages_with_a_total(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "ainv-page")
    eligible(agency_id, aff, 30000)
    assert threshold(portal, agency_id, 1000).status_code == 201
    mine = [submit(b, headers, claim(upload(portal, b, headers), 2000, f"PAGE-{n}")).json()["id"] for n in range(3)]
    a, h = admin(portal, "ainv-page-admin")
    read = lambda **q: a.get(ADMIN_INV, params=q, headers=h)  # noqa: E731
    everything = read(limit=200).json()
    total = everything["total"]
    assert (everything["limit"], everything["offset"]) == (200, 0) and total >= 3
    pages = [read(limit=1, offset=n).json() for n in range(total + 1)]
    ids = [i["id"] for p in pages for i in p["invoices"]]
    assert {p["total"] for p in pages} == {total} and pages[-1]["invoices"] == []
    assert len(ids) == len(set(ids)) == total and set(mine) <= set(ids)
    assert a.post(f"{ADMIN_INV}/{mine[0]}/decision", json={"action": "reject", "reason": "x"}, headers=h).status_code == 200
    assert read().json()["total"] == total - 1 and read(state="all").json()["total"] >= total  # counts the state shown
    for bad in ({"offset": -1}, {"limit": 0}, {"limit": 201}):
        assert read(**bad).status_code == 422
