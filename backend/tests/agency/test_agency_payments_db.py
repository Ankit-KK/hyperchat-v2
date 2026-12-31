"""Partner Program item 12 (0106): agency payment records, the 'paid' state and its void path, fail-closed and records
only (no code path sends money). Off by default twice: the route answers 503 while HYPERCHAT_AGENCY_PAYMENTS_ENABLED is
false, and the database refuses while its 'payments' switch record is off. One full payment per invoice (OD-P7); a
void returns it to approved and its reference is never reused for that invoice; 0080's funds hold and portal access
decide, a 'restricted' agency may be paid (OD-P5); the payout walker's predicate; the guard; grants; the lock order.

Country rows, switch records, verifications and accruals are written TEST-ONLY, as the owner."""

import json
import threading
from datetime import date, timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb

from tests.agency.test_agency_commission_rates_db import admin, admin_id
from tests.agency.test_agency_invoicing_db import ADMIN_INV, AG, INV, balance, claim, eligible, partner, store, submit, \
    threshold, upload  # noqa: F401 (store: the fixture)
from tests.agency.test_agency_payout_countries_db import _forget_countries, country, relocate  # noqa: F401
from tests.agency.test_agency_portal_db import AGENCY, portal  # noqa: F401 (portal: the fixture)
from tests.integration import DOMAIN, db, fixture_db, make_user, requires_db
from tests.payments.safeguard_standin import AGENCY as AGENCY_SAFEGUARDS, safeguards_present
from tests.payments.test_ledger_db import LEDGER, as_role

pytestmark = requires_db
PAYABLE = "SELECT invoice_id::text FROM public.agency_invoices_payable(clock_timestamp())"
# what every record of a transfer names since 9144: its time (here the evidence shows only the day) and the documents
EVIDENCE = {"transferred_at": None,
            "documents": [{"kind": "bank_receipt", "sha256": "ab" * 32, "name": "TEST-ONLY-statement.pdf"}]}
EVIDENCE_SQL = f"NULL, '{json.dumps(EVIDENCE['documents'])}'"


def payments_switch(enabled: bool) -> None:
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.agency_finance_switches (switch, enabled, evidence, reason) "
                     "VALUES ('payments', %s, '{\"fixture\": true}', 'test')", (enabled,))


@pytest.fixture(autouse=True)
def _forget_switches():
    yield
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.agency_finance_switches DISABLE TRIGGER agency_finance_switches_append_only")
        conn.execute("DELETE FROM public.agency_finance_switches WHERE reason = 'test'")
        conn.execute("ALTER TABLE public.agency_finance_switches ENABLE TRIGGER agency_finance_switches_append_only")


@pytest.fixture
def enabled(portal):  # noqa: F811
    """HYPERCHAT_AGENCY_PAYMENTS_ENABLED=true for the app (TEST-ONLY), and the database's switch record on."""
    before = portal.app_state.settings
    portal.app_state.settings = before.model_copy(update={"agency_payments_enabled": True})
    with safeguards_present(AGENCY_SAFEGUARDS):
        payments_switch(True)
        yield portal
    portal.app_state.settings = before


def verified(agency_id: str, local: str) -> None:
    """TEST-ONLY: a complete payee verification for the agency's current country (0104)."""
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.agency_payee_verifications (agency_id, evidence, verified_by, country_code, "
                     "legal_name, registered_address, payout_method, account_last4, bank_code) SELECT g.id, "
                     "'{\"fixture\": true}', %s, g.country_code, 'Northwind Talent LLP', '1 MG Road', 'bank_transfer', "
                     "'1234', 'HDFC0001234' FROM public.agencies g WHERE g.id = %s",
                     (make_user(local + "-ver" + DOMAIN, role="admin"), agency_id))


def approved(app, local: str, code: str, amount: int = 3000, eligible_minor: int = 10000) -> tuple:
    """An approved invoice of a verified agency in an enabled country (INR): (agency browser, headers, agency, invoice,
    admin browser, admin headers)."""
    b, headers, agency_id, aff = partner(app, local)
    relocate(agency_id, code)
    country(code, True, ("INR",))
    verified(agency_id, local)
    eligible(agency_id, aff, eligible_minor)
    assert threshold(app, agency_id, 1000).status_code == 201
    invoice = submit(b, headers, claim(upload(app, b, headers), amount, f"{local}-1")).json()["id"]
    with fixture_db() as conn:  # TEST-ONLY: what the document validator records (D2)
        conn.execute("UPDATE public.agency_invoices SET document_state = 'clean' WHERE id = %s", (invoice,))
    a, h = admin(app, local + "-root")
    for action in ("review", "approve"):
        r = a.post(f"{ADMIN_INV}/{invoice}/decision", json={"action": action}, headers=h)
        assert r.status_code == 200, r.text
    return b, headers, agency_id, invoice, a, h


def pay(a, h, invoice: str, reference: str = "UTR0001", paid_on: date | None = None, method: str = "bank_transfer"):
    return a.post(f"{ADMIN_INV}/{invoice}/payment", headers=h, json={
        "paid_on": (paid_on or date.today()).isoformat(), "method": method, "reference": reference, **EVIDENCE})


def void(a, h, invoice: str, reason: str = "entered against the wrong invoice"):
    return a.post(f"{ADMIN_INV}/{invoice}/payment/void", headers=h, json={"reason": reason})


def test_off_by_default_twice(portal, store):  # noqa: F811
    _, _, _, invoice, a, h = approved(portal, "apay-off", "XK")
    r = pay(a, h, invoice)
    assert (r.status_code, r.json()["code"]) == (503, "payments_unavailable")  # the setting
    before = portal.app_state.settings
    portal.app_state.settings = before.model_copy(update={"agency_payments_enabled": True})
    try:
        r = pay(a, h, invoice)
        assert (r.status_code, r.json()["code"]) == (409, "payments_disabled")  # the database's own switch record
    finally:
        portal.app_state.settings = before


def test_a_full_payment_its_void_and_no_reused_reference(enabled, store):  # noqa: F811
    b, _, agency_id, invoice, a, h = approved(enabled, "apay-flow", "XL")
    with as_role(LEDGER) as conn:
        assert invoice in [r[0] for r in conn.execute(PAYABLE).fetchall()]  # the payable list
    r = pay(a, h, invoice, paid_on=date.today() + timedelta(days=1))
    assert (r.status_code, r.json()["code"]) == (400, "bad_request")  # never in the future
    r = pay(a, h, invoice)
    assert r.status_code == 201 and r.json()["state"] == "paid", r.text
    now = balance(b)
    assert (now["paid_minor"], now["reserved_minor"], now["available_minor"]) == (3000, 0, 7000)
    listed = b.get(INV, headers=AGENCY).json()["invoices"]
    assert [x["payment"] for x in listed if x["id"] == invoice] == [{"paid_on": date.today().isoformat(),
                                                                       "method": "bank_transfer",
                                                                       "reference": "UTR0001"}]
    assert pay(a, h, invoice, "UTR0002").json()["code"] == "invalid_state"  # one payment per invoice (OD-P7)
    with as_role(LEDGER) as conn:
        assert invoice not in [r[0] for r in conn.execute(PAYABLE).fetchall()]
    with fixture_db() as conn:  # the guard: a live payment keeps it paid
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE public.agency_invoices SET state = 'approved' WHERE id = %s", (invoice,))
    assert void(a, h, invoice, "").status_code == 422
    r = void(a, h, invoice)
    assert r.status_code == 200 and r.json()["state"] == "approved", r.text
    voided = r.json()["payment_id"]
    assert balance(b)["paid_minor"] == 0 and balance(b)["reserved_minor"] == 3000
    for ref in ("UTR0001", "utr0001", "UTR0003"):  # after a void the next record is a linked, reasoned correction
        assert pay(a, h, invoice, ref).json()["code"] == "correction_required"
    r = a.post(f"{ADMIN_INV}/{invoice}/payment/correct", headers=h, json={
        "corrects_payment_id": voided, "correction_reason": "mistyped reference", "paid_on": date.today().isoformat(),
        "method": "bank_transfer", "reference": "UTR0003", **EVIDENCE})
    assert r.status_code == 201, r.text
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*), count(v.payment_id) FROM public.agency_invoice_payments p LEFT JOIN "
                            "public.agency_invoice_payment_voids v ON v.payment_id = p.id WHERE p.invoice_id = %s",
                            (invoice,)).fetchone() == (2, 1)  # the voided row stays, marked by its sibling
        with pytest.raises(psycopg.errors.InsufficientPrivilege):  # append-only, the owner too
            conn.execute("DELETE FROM public.agency_invoice_payment_voids")


def test_a_live_reference_is_not_reused_for_another_invoice(enabled, store):  # noqa: F811
    _, _, _, first, a, h = approved(enabled, "apay-ref1", "XM")
    _, _, _, second, _, _ = approved(enabled, "apay-ref2", "XN")
    assert pay(a, h, first, "UTR-SHARED").status_code == 201
    assert pay(a, h, second, "UTR-SHARED").json()["code"] == "reference_in_use"
    assert pay(a, h, second, "utr-shared").json()["code"] == "reference_in_use"  # case-insensitive
    assert pay(a, h, second, "UTR-SHARED", method="wire").json()["code"] == "reference_in_use"  # any method (OD-P7)
    with fixture_db() as conn:  # stored as typed
        assert conn.execute("SELECT reference FROM public.agency_invoice_payments WHERE invoice_id = %s",
                            (first,)).fetchone()[0] == "UTR-SHARED"
    assert pay(a, h, second, "UTR-OTHER").status_code == 201


RECORD = ("SELECT o_result FROM public.agency_invoice_payment_record(%s, %s, current_date, 'bank_transfer', %s, NULL, "
          f"NULL, {EVIDENCE_SQL})")


def failed_checks(invoice: str) -> list[str]:
    """Of its one payment, and the same on the exception that goes with it. Never cleared, so the transfer stays
    unauthorized and the owner is told."""
    with fixture_db() as conn:
        (row,) = conn.execute("SELECT p.failed_checks, x.failed_checks, x.\"authorization\" FROM "
                              "public.agency_invoice_payments p LEFT JOIN public.agency_transfer_exceptions x "
                              "ON x.id = p.exception_id WHERE p.invoice_id = %s", (invoice,)).fetchall()
        told = conn.execute("SELECT severity FROM public.system_alerts WHERE context ->> 'invoice_id' = %s "
                            "AND context ->> 'kind' = 'agency_transfer_exception'", (invoice,)).fetchall()
    assert row[0] == row[1]
    assert row[2] == "none" and told == [("error",)], (row, told)
    return row[0]


def direct_payment(conn, invoice: str, actor: str, reference: str, corrects: str | None = None,
                   reason: str | None = None, method: str = "wire", less: int = 0, currency: str | None = None) -> str:
    """TEST-ONLY: a payment written past the functions, by the tables' owner, with the exception it needs (9144).
    less, currency: the exception names that much less, or another currency."""
    documents = Jsonb(EVIDENCE["documents"])
    with conn.transaction():
        exception = conn.execute(
            "INSERT INTO public.agency_transfer_exceptions (invoice_id, currency, amount_minor, reference, reference_key, "
            "paid_on, documents, \"authorization\", failed_checks, reason, reason_salt, reason_sha256, actor_user_id) "
            "SELECT i.id, COALESCE(%s, i.currency), i.amount_minor - %s, %s, public.agency_reference_key(%s), current_date, %s, 'none', "
            "'{not_signed}', 'x', repeat('a', 32), encode(sha256(convert_to(repeat('a', 32) || ':x', 'UTF8')), 'hex'), %s "
            "FROM public.agency_invoices i WHERE i.id = %s RETURNING id",
            (currency, less, reference, reference, documents, actor, invoice)).fetchone()[0]
        return conn.execute(
            "INSERT INTO public.agency_invoice_payments (invoice_id, agency_id, currency, amount_minor, paid_on, method, "
            "reference, corrects_payment_id, correction_reason, recorded_by, documents, exception_id, failed_checks) "
            "SELECT i.id, i.agency_id, i.currency, i.amount_minor, current_date, %s, %s, %s, %s, %s, %s, %s, "
            "'{not_signed}' FROM public.agency_invoices i WHERE i.id = %s RETURNING id::text",
            (method, reference, corrects, reason, actor, documents, exception, invoice)).fetchone()[0]


def test_two_agencies_never_record_one_reference_at_once(enabled, store):  # noqa: F811
    """The per-agency locks alone let two agencies pass the reference check together; the reference lock makes the
    second wait, then see the first."""
    _, _, _, first, _, _ = approved(enabled, "apay-race1", "XT")
    _, _, _, second, _, _ = approved(enabled, "apay-race2", "XU")
    actor = admin_id("apay-race1-root")
    result, done = {}, threading.Event()

    def second_record():
        with db() as c:
            result["value"] = c.execute(RECORD, (second, actor, "utr-race")).fetchone()[0]
        done.set()
    with db() as conn:
        conn.execute("BEGIN")
        assert conn.execute(RECORD, (first, actor, "UTR-RACE")).fetchone()[0] == "paid"
        worker = threading.Thread(target=second_record)
        worker.start()
        assert not done.wait(1.5), "the second agency's record did not wait for the reference"
        conn.execute("COMMIT")
    worker.join(10)
    assert result.get("value") == "reference_in_use", result


def test_a_negative_balance_is_never_payable(enabled, store):  # noqa: F811
    """OD-L3: an approved invoice whose eligible commission was taken away after approval (here a for-cause hold on
    its partnership, which 0080's balance no longer counts) leaves available below 0. The payout walker's predicate leaves
    it out; a transfer that happened anyway is recorded with that finding (9144, owner 2026-12-30)."""
    b, _, agency_id, invoice, a, h = approved(enabled, "apay-neg", "XV")
    with fixture_db() as conn:
        aff = conn.execute("SELECT affiliation_id FROM public.agency_commission_accruals WHERE agency_id = %s LIMIT 1",
                           (agency_id,)).fetchone()[0]
        conn.execute("INSERT INTO public.agency_for_cause_holds (agency_id, affiliation_id, opened_by, note, "
                     "recorded_by) VALUES (%s, %s, 'owner', 'test hold', 'test')", (agency_id, aff))
    assert balance(b)["available_minor"] < 0
    with as_role(LEDGER) as conn:
        assert invoice not in [r[0] for r in conn.execute(PAYABLE).fetchall()]
    r = pay(a, h, invoice)
    assert r.status_code == 201 and "negative_balance" in failed_checks(invoice), r.text


@pytest.mark.parametrize("change, code", [
    ("suspend", "agency_suspended"),
    ("close_for_cause", "for_cause_hold"),
    ("revoke", "agency_unverified"),
    ("country_off", "country_not_enabled"),
    ("currency_off", "currency_not_enabled"),
])
def test_each_failed_condition_with_everything_else_satisfied(enabled, store, change, code):  # noqa: F811
    """Not payable; a transfer that happened anyway is recorded with that finding, never refused (9144)."""
    _, _, agency_id, invoice, a, h = approved(enabled, f"apay-no-{change[:7]}", "XO" if change != "currency_off" else "XQ")
    if change == "suspend":
        with fixture_db() as conn:
            conn.execute("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency_id,))
    elif change == "close_for_cause":  # 0080 opens an agency-wide hold
        assert a.post(f"{AG}/{agency_id}/close", json={"cause": "for_cause", "note": "breach"},
                      headers=h).status_code == 200
    elif change == "revoke":
        with fixture_db() as conn:
            conn.execute("INSERT INTO public.agency_payee_verifications (agency_id, evidence, verified_by, action, "
                         "reason) VALUES (%s, '{\"fixture\": true}', %s, 'revoked', 'test')",
                         (agency_id, admin_id(f"apay-no-{change[:7]}-root")))
    elif change == "country_off":
        country("XO", False, ())
    else:
        country("XQ", True, ("USD",))
    with as_role(LEDGER) as conn:
        assert invoice not in [r[0] for r in conn.execute(PAYABLE).fetchall()]
    r = pay(a, h, invoice)
    assert r.status_code == 201 and code in failed_checks(invoice), r.text


def test_a_restricted_agency_may_be_paid(enabled, store):  # noqa: F811
    """OD-P5 (owner 2026-12-05): a closure not for cause leaves a restricted portal; its legitimate commission stays
    payable."""
    _, _, agency_id, invoice, a, h = approved(enabled, "apay-rest", "XR")
    assert a.post(f"{AG}/{agency_id}/close", json={"cause": "agency_request", "note": "wound down"},
                  headers=h).status_code == 200
    with as_role(LEDGER) as conn:
        assert invoice in [r[0] for r in conn.execute(PAYABLE).fetchall()]
    assert pay(a, h, invoice).status_code == 201


def test_an_open_payment_never_blocks_an_accrual_but_holds_a_suspension(enabled, store):  # noqa: F811
    """The lock order: the agencies row FOR SHARE, then 0074's lock, then the invoice."""
    _, _, agency_id, invoice, _, _ = approved(enabled, "apay-lock", "XS")
    actor = admin_id("apay-lock-root")
    with fixture_db() as conn:
        aff = conn.execute("SELECT affiliation_id::text FROM public.agency_commission_accruals WHERE agency_id = %s "
                           "LIMIT 1", (agency_id,)).fetchone()[0]

    def start(statement, args):
        done = threading.Event()

        def run():
            with fixture_db() as c:
                c.execute(statement, args)
            done.set()
        t = threading.Thread(target=run)
        t.start()
        return t, done
    with db() as conn:
        conn.execute("BEGIN")
        assert conn.execute("SELECT o_result FROM public.agency_invoice_payment_record(%s, %s, current_date, "
                            f"'bank_transfer', 'UTR-LOCK', NULL, NULL, {EVIDENCE_SQL})", (invoice, actor)).fetchone()[0] == "paid"
        t1, inserted = start(
            "INSERT INTO public.agency_commission_accruals (donation_id, affiliation_id, agency_id, streamer_id, "
            "currency, rate_bp, fee_bp, applied_bp, amount_minor, amount_inr_paise, state, hold_reason, ledger_entry_id) "
            "VALUES (gen_random_uuid(), %s, %s, gen_random_uuid(), 'INR', 300, 1100, 300, 1, 1, 'accrued', NULL, "
            "(SELECT COALESCE(max(ledger_entry_id), 0) + 900000000 FROM public.agency_commission_accruals))",
            (aff, agency_id))
        insert_done = inserted.wait(3)
        t2, suspended = start("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency_id,))
        suspension_waited = not suspended.wait(1.5)
        conn.execute("COMMIT")
    t1.join(10)
    t2.join(10)
    assert insert_done and suspension_waited and suspended.is_set()


def test_runtime_roles_write_nothing_and_the_walker_only_reads(portal):  # noqa: F811
    with db() as conn:
        for sql in ("INSERT INTO public.agency_invoice_payments (invoice_id) VALUES (gen_random_uuid())",
                    "SELECT * FROM public.agency_invoices_payable(now())"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
        assert conn.execute("SELECT count(*) FROM public.agency_invoice_payments").fetchone()  # app reads
    with as_role(LEDGER) as conn:
        conn.execute(PAYABLE).fetchall()  # executable by the poster role (read-only)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM public.agency_invoice_payment_record(gen_random_uuid(), gen_random_uuid(), "
                         f"current_date, 'wire', 'x', NULL, NULL, {EVIDENCE_SQL})")
