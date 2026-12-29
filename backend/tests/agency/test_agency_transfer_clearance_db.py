"""The owner's clearance before an agency transfer, and the record of a transfer that really happened, on PostgreSQL.
Only the recorded owner clears, with a passkey, for 24 hours and for exactly the invoice, amount and verified details; a
transfer without a full proof is recorded as an exception, never hidden and never paid twice.

Agencies, verifications, switches, bank evidence and past times are written TEST-ONLY, as the owner."""

import secrets
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest
from psycopg.types.json import Jsonb

from tests.agency.test_agency_commission_rates_db import admin_id
from tests.agency.test_agency_invoicing_db import balance, store  # noqa: F401 (store: the fixture)
from tests.agency.test_agency_payment_safeguards_db import books, payable
from tests.agency.test_agency_payments_db import (  # noqa: F401 (_forget_switches, enabled: fixtures)
    _forget_switches,
    approved,
    enabled,
    payments_switch,
    verified,
)
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture `enabled` needs)
from tests.integration import db, fixture_db, requires_db
from tests.payments.safeguard_standin import AGENCY, safeguards_present
from tests.payments.test_ledger_settlement_db import importer  # noqa: F401 (the recorded owner, enrolled)
from tests.stepup.test_audit_record_rights_db import RUNTIME
from tests.stepup.test_stepup_db import enrolled, verifier  # noqa: F401 (verifier: importer's fixture)

pytestmark = requires_db
INDIA = ZoneInfo("Asia/Kolkata")
CLEAR = "SELECT public.agency_invoice_clear(%s)"
REPORT = "SELECT public.agency_transfer_report(%s, %s)"
RESOLVE = "SELECT public.agency_transfer_exception_resolve(%s, %s)"
CHECK = "SELECT public.agency_invoice_clearance_check(%s)"
NOTE = "SELECT public.agency_clearance_ends_note()"
RECORD = ("SELECT o_result FROM public.agency_invoice_payment_record(%s, %s, %s, 'bank_transfer', %s, NULL, NULL, "
          "%s, %s)")
TABLES = ("agency_invoice_clearances", "agency_invoice_clearance_ends", "agency_transfer_exceptions",
          "agency_transfer_exception_resolutions")


# ── helpers ───────────────────────────────────────────────────

def rows(sql: str, *args) -> list:
    with fixture_db() as conn:
        return conn.execute(sql, args).fetchall()


def document() -> dict:
    return {"kind": "bank_receipt", "sha256": secrets.token_hex(32), "name": "TEST-ONLY-transfer.pdf"}


def signed_documents(documents: list[dict]) -> list[dict]:
    return sorted(({"kind": d["kind"], "sha256": d["sha256"]} for d in documents),
                  key=lambda d: (d["kind"], d["sha256"]))


def facts(invoice: str) -> dict:
    """What the database signs from the locked rows."""
    agency, currency, amount = rows("SELECT agency_id::text, currency, amount_minor FROM public.agency_invoices "
                                    "WHERE id = %s", invoice)[0]
    return {"agency": agency, "currency": currency, "amount_minor": amount}


def clear(owner, invoice: str, *, who=None, **signed) -> dict:  # noqa: F811
    number, verification = rows(
        "SELECT i.invoice_number, (SELECT v.id::text FROM public.agency_payee_verifications v WHERE v.agency_id = "
        "i.agency_id ORDER BY v.verified_at DESC, v.id DESC LIMIT 1) FROM public.agency_invoices i WHERE i.id = %s",
        invoice)[0]
    params = {**facts(invoice), "invoice_number": number, "payee_verification": verification, **signed}
    return owner.present("agency.invoice.clear", f"agency-invoice:{invoice}", params,
                         lambda conn: conn.execute(CLEAR, (invoice,)).fetchone()[0], who=who)


def transfer(invoice: str, reference: str, at: datetime | None, **kw) -> dict:
    """A bank transfer as its evidence shows it. at=None: the evidence shows only the day (today)."""
    known = facts(invoice)
    return {"currency": known["currency"], "amount_minor": known["amount_minor"], "reference": reference,
            "paid_on": (at or datetime.now(UTC)).astimezone(INDIA).date().isoformat(),
            "transferred_at": int(at.timestamp()) if at else None, "reason": "seen on the bank statement",
            "documents": [document()], "corrects": None, **kw}


def report(owner, invoice: str, record: dict, *, who=None, **signed) -> dict:  # noqa: F811
    params = {**record, "agency": facts(invoice)["agency"], "documents": signed_documents(record["documents"]),
              **signed}
    return owner.present("agency.transfer.report", f"agency-invoice:{invoice}", params,
                         lambda conn: conn.execute(REPORT, (invoice, Jsonb(record))).fetchone()[0], who=who)


def record_payment(local: str, invoice: str, t: dict) -> str:
    """The payment record as the route calls it (stepup_enforcement 'draft': no grant is needed there today)."""
    at = datetime.fromtimestamp(t["transferred_at"], UTC) if t["transferred_at"] is not None else None
    with db() as conn:
        return conn.execute(RECORD, (invoice, admin_id(local + "-root"), t["paid_on"], t["reference"], at,
                                     Jsonb(t["documents"]))).fetchone()[0]


def resolve(owner, exception: int, outcome: str, *, who=None) -> dict:  # noqa: F811
    invoice, currency, amount, reference = rows(
        "SELECT invoice_id::text, currency, amount_minor, reference FROM public.agency_transfer_exceptions "
        "WHERE id = %s", exception)[0]
    body = {"outcome": outcome, "reason": "checked with the bank", "documents": [document()]}
    params = {**body, "documents": signed_documents(body["documents"]), "invoice": invoice, "currency": currency,
              "agency": facts(invoice)["agency"], "amount_minor": amount, "reference": reference}
    return owner.present("agency.transfer.exception.resolve", f"agency-transfer-exception:{exception}", params,
                         lambda conn: conn.execute(RESOLVE, (exception, Jsonb(body))).fetchone()[0], who=who)


def exceptions(invoice: str) -> list[dict]:
    return [r[0] for r in rows("SELECT to_jsonb(e) FROM public.agency_transfer_exceptions e WHERE e.invoice_id = %s "
                               "ORDER BY e.id", invoice)]


def ends(invoice: str) -> list[str]:
    return [r[0] for r in rows("SELECT n.kind FROM public.agency_invoice_clearance_ends n JOIN "
                               "public.agency_invoice_clearances c ON c.id = n.clearance_id WHERE c.invoice_id = %s "
                               "ORDER BY n.id", invoice)]


def alerts(invoice: str) -> list[tuple]:
    return rows("SELECT severity, context ->> 'kind' FROM public.system_alerts WHERE context ->> 'invoice_id' = %s "
                "ORDER BY created_at, id", invoice)


def state(invoice: str) -> str:
    return rows("SELECT state FROM public.agency_invoices WHERE id = %s", invoice)[0][0]


def move_clearance(invoice: str, start: datetime) -> None:
    """TEST-ONLY: the clearance was given at `start`; its length stays."""
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.agency_invoice_clearances DISABLE TRIGGER USER")
        conn.execute("UPDATE public.agency_invoice_clearances SET valid_until = %s + (valid_until - valid_from), "
                     "valid_from = %s WHERE invoice_id = %s", (start, start, invoice))
        conn.execute("ALTER TABLE public.agency_invoice_clearances ENABLE TRIGGER USER")


def invoice_of(app, local: str, code: str) -> tuple:
    """An approved invoice, five days old (TEST-ONLY), so that a transfer of yesterday is not before it:
    (agency browser, agency, invoice)."""
    b, _, agency, invoice, _, _ = approved(app, local, code)
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.agency_invoices DISABLE TRIGGER USER")
        conn.execute("UPDATE public.agency_invoices SET invoice_date = invoice_date - 5 WHERE id = %s", (invoice,))
        conn.execute("ALTER TABLE public.agency_invoices ENABLE TRIGGER USER")
    return b, agency, invoice


def cleared(owner, invoice: str) -> None:  # noqa: F811
    """Cleared by the owner one minute ago."""
    assert clear(owner, invoice)["result"] == "cleared"
    move_clearance(invoice, now() - timedelta(minutes=1))


def now() -> datetime:
    return rows("SELECT clock_timestamp()")[0][0]


# ── only the owner ────────────────────────────────────────────────

def test_only_the_owner_clears_and_only_with_a_passkey(enabled, store, importer, verifier):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-own", "XK")
    other = enrolled(verifier, "aclr-own-other")
    with db() as conn, conn.transaction():
        assert conn.execute(CLEAR, (invoice,)).fetchone()[0]["result"] == "step_up_required"  # in 'draft' too
    assert clear(importer, invoice, who=other)["result"] == "not_owner"
    assert rows("SELECT count(*) FROM public.agency_invoice_clearances WHERE invoice_id = %s", invoice)[0][0] == 0
    assert clear(importer, invoice)["result"] == "cleared"
    start, until, amount = rows("SELECT valid_from, valid_until, amount_minor FROM public.agency_invoice_clearances "
                                "WHERE invoice_id = %s", invoice)[0]
    assert (until - start, amount) == (timedelta(hours=24), 3000)
    assert clear(importer, invoice)["result"] == "already_cleared"


@pytest.mark.parametrize("value", [{"amount_minor": 2999}, {"currency": "USD"}, {"invoice_number": "other"},
                                   {"agency": "00000000-0000-0000-0000-000000000000"},
                                   {"payee_verification": "00000000-0000-0000-0000-000000000000"}])
def test_a_clearance_is_for_exactly_what_was_signed(enabled, store, importer, value):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-sig-" + next(iter(value))[:6], "XL")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        clear(importer, invoice, **value)
    assert rows("SELECT count(*) FROM public.agency_invoice_clearances WHERE invoice_id = %s", invoice)[0][0] == 0


def test_no_table_takes_a_direct_write(enabled, store, importer):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-direct", "XM")
    assert clear(importer, invoice)["result"] == "cleared"
    before = [rows(f"SELECT to_jsonb(t) FROM public.{t} t ORDER BY id") for t in TABLES]
    copy = ("INSERT INTO public.agency_invoice_clearances SELECT (jsonb_populate_record(c, "
            "jsonb_build_object('id', c.id + 1000000, 'attempt', c.attempt + 1))).* "
            "FROM public.agency_invoice_clearances c WHERE c.invoice_id = %s")
    with fixture_db() as conn, pytest.raises(psycopg.Error, match="owner"):  # the owner of the tables has no passkey
        conn.execute(copy.replace("INSERT INTO public.agency_invoice_clearances",
                                  "INSERT INTO public.agency_invoice_clearances OVERRIDING SYSTEM VALUE"), (invoice,))
    for table in TABLES:
        for sql in (f"DELETE FROM public.{table}", f"TRUNCATE public.{table} CASCADE"):
            with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
        for role in RUNTIME:
            held = rows("SELECT p FROM unnest(ARRAY['INSERT', 'UPDATE', 'DELETE', 'TRUNCATE']) p "
                        "WHERE has_table_privilege(%s, %s, p)", role, f"public.{table}")
            assert held == [], (table, role)
    assert [rows(f"SELECT to_jsonb(t) FROM public.{t} t ORDER BY id") for t in TABLES] == before


# ── what ends a clearance, for good ─────────────────────────────────────

def test_changed_bank_details_end_it_and_the_same_details_do_not_bring_it_back(enabled, store, importer):  # noqa: F811
    _, agency, invoice = invoice_of(enabled, "aclr-bank", "XN")
    cleared(importer, invoice)
    with db() as conn:
        assert conn.execute(CHECK, (invoice,)).fetchone()[0]["result"] == "ok"
    verified(agency, "aclr-bank2")  # the same details, verified again
    with db() as conn:
        assert conn.execute(CHECK, (invoice,)).fetchone()[0]["result"] == "clearance_changed"
    time.sleep(1.1)  # the evidence knows whole seconds: the transfer is surely after the change
    t = transfer(invoice, "UTR-BANK", now())
    assert record_payment("aclr-bank", invoice, t) == "paid"
    assert [(e["authorization"], e["failed_checks"]) for e in exceptions(invoice)] == [("none", ["clearance_changed"])]


def test_it_ends_after_24_hours_without_any_row_and_the_row_comes_once(enabled, store, importer):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-time", "XO")
    assert clear(importer, invoice)["result"] == "cleared"
    move_clearance(invoice, now() - timedelta(hours=24, seconds=1))
    with db() as conn:
        assert conn.execute(CHECK, (invoice,)).fetchone()[0]["result"] == "clearance_expired"
    assert ends(invoice) == []
    for _ in range(2):  # the hourly job, late and twice
        with db() as conn:
            conn.execute(NOTE)
    assert ends(invoice) == ["expired"]
    assert rows("SELECT n.ended_at = c.valid_until, n.recorded_at > n.ended_at FROM "
                "public.agency_invoice_clearance_ends n JOIN public.agency_invoice_clearances c ON c.id = "
                "n.clearance_id WHERE c.invoice_id = %s", invoice) == [(True, True)]


# ── how a transfer is recorded ────────────────────────────────────────────

def test_a_cleared_transfer_with_its_time_is_paid_without_an_exception(enabled, store, importer):  # noqa: F811
    b, _, invoice = invoice_of(enabled, "aclr-good", "XQ")
    cleared(importer, invoice)
    assert invoice not in payable()
    assert record_payment("aclr-good", invoice, transfer(invoice, "UTR-GOOD", now())) == "paid"
    assert exceptions(invoice) == [] and state(invoice) == "paid"
    assert rows("SELECT p.clearance_id = c.id, p.exception_id, p.failed_checks FROM public.agency_invoice_payments p "
                "JOIN public.agency_invoice_clearances c USING (invoice_id) WHERE p.invoice_id = %s",
                invoice) == [(True, None, [])]
    assert alerts(invoice) == [("info", "agency_payment_recorded")]  # the owner hears of every payment
    assert (balance(b)["paid_minor"], balance(b)["reserved_minor"]) == (3000, 0)


@pytest.mark.parametrize("seconds, value", [(-1, "none"), (0, "shown"), (86399, "shown"), (86400, "none")])
def test_both_ends_of_the_24_hours(enabled, store, importer, seconds, value):  # noqa: F811
    local = f"aclr-edge{seconds}".replace("-1", "m1")
    _, _, invoice = invoice_of(enabled, local, "XR")
    assert clear(importer, invoice)["result"] == "cleared"
    start = now().replace(microsecond=0) - timedelta(hours=26)
    move_clearance(invoice, start)
    t = transfer(invoice, "UTR-" + local.upper(), start + timedelta(seconds=seconds))
    assert record_payment(local, invoice, t) == "paid"
    assert [e["authorization"] for e in exceptions(invoice)] == ([] if value == "shown" else ["none"])


def test_a_day_without_a_time_is_not_shown_and_an_uncleared_transfer_is_none(enabled, store, importer):  # noqa: F811
    _, _, known = invoice_of(enabled, "aclr-day", "XS")
    _, _, uncleared = invoice_of(enabled, "aclr-none", "XT")
    cleared(importer, known)
    assert record_payment("aclr-day", known, transfer(known, "UTR-DAY", None)) == "paid"
    assert record_payment("aclr-none", uncleared, transfer(uncleared, "UTR-NONE", now())) == "paid"
    found = [(e["authorization"], e["failed_checks"]) for i in (known, uncleared) for e in exceptions(i)]
    assert found == [("not_shown", ["time_not_shown"]), ("none", ["not_cleared"])]
    assert all(("error", "agency_transfer_exception") in alerts(i) for i in (known, uncleared))


def test_a_later_suspension_is_stored_and_does_not_take_the_authorization_away(enabled, store, importer):  # noqa: F811
    _, agency, invoice = invoice_of(enabled, "aclr-susp", "XU")
    cleared(importer, invoice)
    t = transfer(invoice, "UTR-SUSP", now())
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency,))
    assert record_payment("aclr-susp", invoice, t) == "paid"
    assert [(e["authorization"], e["failed_checks"]) for e in exceptions(invoice)] == [("shown", ["agency_suspended"])]


def test_evidence_is_needed_and_the_day_is_the_indian_one(enabled, store, importer):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-evid", "XV")
    t = transfer(invoice, "UTR-EVID", now())
    wrong_day = (datetime.fromisoformat(t["paid_on"]) - timedelta(days=1)).date().isoformat()
    ahead = now() + timedelta(minutes=5)
    for bad in ({**t, "documents": []}, {**t, "documents": [document()] * 2}, {**t, "paid_on": wrong_day},
                {**t, "documents": [document() for _ in range(21)]}, transfer(invoice, "UTR-EVID", ahead)):
        assert record_payment("aclr-evid", invoice, bad) == "bad_request"
        assert report(importer, invoice, bad)["result"] == "bad_request"
    assert (state(invoice), exceptions(invoice)) == ("approved", [])


# ── a report is never refused because payments are closed ─────────────────────────

def test_a_report_works_while_everything_is_closed_and_blocks_the_invoice(enabled, store, importer,  # noqa: F811
                                                                          verifier):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-rep", "XW")
    administrator = enrolled(verifier, "aclr-rep-admin")
    t = transfer(invoice, "UTR-REP", now())
    payments_switch(False)
    with safeguards_present(AGENCY, "ARRAY['check_before_transfer']"):
        assert record_payment("aclr-rep", invoice, t) == "payments_disabled"
        assert report(importer, invoice, t, who=administrator)["result"] == "reported"  # any administrator's passkey
    assert (state(invoice), [e["authorization"] for e in exceptions(invoice)]) == ("approved", ["none"])
    assert invoice not in payable() and clear(importer, invoice)["result"] == "transfer_reported"
    with db() as conn, conn.transaction():
        assert conn.execute(REPORT, (invoice, Jsonb(t))).fetchone()[0]["result"] == "step_up_required"


def test_a_report_and_its_later_payment_are_one_exception(enabled, store, importer):  # noqa: F811
    _, agency, invoice = invoice_of(enabled, "aclr-one", "XX")
    t = transfer(invoice, "UTR One 1", now())
    assert report(importer, invoice, t)["result"] == "reported"
    assert record_payment("aclr-one", invoice, {**t, "documents": [document()]}) == "report_differs"
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency,))
    assert record_payment("aclr-one", invoice, {**t, "reference": "utrone1"}) == "paid"  # the same reference
    (exception,) = exceptions(invoice)
    assert rows("SELECT exception_id, failed_checks FROM public.agency_invoice_payments WHERE invoice_id = %s",
                invoice) == [(exception["id"], ["not_cleared", "agency_suspended"])]
    kinds = [kind for _, kind in alerts(invoice)]
    assert kinds.count("agency_transfer_exception") == 2  # the report, and the check that failed only afterwards


# ── one reference, one transfer ─────────────────────────────────────────

def test_one_reference_on_two_invoices_blocks_both_until_the_owner_decides(enabled, store, importer):  # noqa: F811
    _, _, first = invoice_of(enabled, "aclr-ref1", "XK")
    _, _, second = invoice_of(enabled, "aclr-ref2", "XL")
    at = now()
    assert report(importer, first, transfer(first, "UTR-TWICE", at))["result"] == "reported"
    assert report(importer, second, transfer(second, "utr - twice", at))["result"] == "reported"
    (one,), (two,) = exceptions(first), exceptions(second)
    assert "reference_conflict" in two["failed_checks"] and not {first, second} & set(payable())
    assert record_payment("aclr-ref2", second, transfer(second, "UTR-TWICE", at)) == "reference_conflict"
    assert resolve(importer, one["id"], "not_this_invoice")["result"] == "resolved"
    assert resolve(importer, two["id"], "confirmed")["result"] == "resolved"  # the claim goes to the right invoice
    assert first in payable() and second not in payable()
    assert rows("SELECT invoice_id::text FROM public.agency_invoice_payment_references WHERE reference_key = %s",
                "UTR-TWICE") == [(second,)]
    assert len(exceptions(first)) == len(exceptions(second)) == 1  # both reports stay


def test_a_second_real_transfer_for_a_paid_invoice_is_written_down_and_never_a_payment(enabled, store,  # noqa: F811
                                                                                        importer):  # noqa: F811
    b, _, invoice = invoice_of(enabled, "aclr-second", "XM")
    cleared(importer, invoice)
    assert record_payment("aclr-second", invoice, transfer(invoice, "UTR-FIRST", now())) == "paid"
    before = books(invoice)["payments"], balance(b)
    assert report(importer, invoice, transfer(invoice, "UTR-SECOND", now()))["result"] == "reported"
    (exception,) = exceptions(invoice)
    assert "already_paid" in exception["failed_checks"] and state(invoice) == "paid"
    assert (books(invoice)["payments"], balance(b)) == before


def test_a_report_holds_its_reference_until_it_commits(enabled, store, importer):  # noqa: F811
    """The lock of 0106, on the reference without spaces and in capital letters: a second report waits, then sees it."""
    _, _, first = invoice_of(enabled, "aclr-race1", "XN")
    _, _, second = invoice_of(enabled, "aclr-race2", "XO")
    at, seen = now(), []

    def free() -> None:
        seen.append(rows("SELECT pg_try_advisory_xact_lock(1634887014, hashtext('UTR-RACE'))")[0][0])
    record = transfer(first, "utr - race", at)
    params = {**record, "agency": facts(first)["agency"], "documents": signed_documents(record["documents"])}
    result = importer.present("agency.transfer.report", f"agency-invoice:{first}", params,
                              lambda conn: conn.execute(REPORT, (first, Jsonb(record))).fetchone()[0],
                              during=lambda conn: free)  # `free` runs after the report, before its commit
    free()
    assert (result["result"], seen) == ("reported", [False, True])
    assert report(importer, second, transfer(second, "UTR-RACE", at))["result"] == "reported"
    assert len(exceptions(first)) == len(exceptions(second)) == 1


# ── corrections and decisions ───────────────────────────────────────────

def test_a_corrected_report_never_improves_the_value(enabled, store, importer):  # noqa: F811
    _, _, late = invoice_of(enabled, "aclr-fix1", "XQ")
    _, _, good = invoice_of(enabled, "aclr-fix2", "XR")
    for invoice in (late, good):
        cleared(importer, invoice)
    inside = now()
    wrong = transfer(late, "UTR-FIX1", inside - timedelta(hours=1))
    right = transfer(good, "UTR-FIX2", inside)
    assert report(importer, late, wrong)["result"] == report(importer, good, right)["result"] == "reported"
    (a,), (b,) = exceptions(late), exceptions(good)
    assert (a["authorization"], b["authorization"]) == ("none", "shown")
    fix_a = transfer(late, "UTR-FIX1", inside, corrects=a["id"])
    fix_b = transfer(good, "UTR-FIX2", inside, corrects=b["id"])
    assert report(importer, late, fix_a)["result"] == report(importer, good, fix_b)["result"] == "reported"
    assert [e["authorization"] for e in exceptions(late)] == ["none", "none"]  # a second try at the time
    assert [e["authorization"] for e in exceptions(good)] == ["shown", "not_shown"]
    assert report(importer, late, fix_a)["result"] == "already_corrected"
    newest = exceptions(late)[-1]["id"]
    assert resolve(importer, newest, "confirmed")["result"] == "resolved"
    again = transfer(late, "UTR-FIX1", inside, corrects=newest)
    assert report(importer, late, again)["result"] == "already_resolved"


def test_only_the_owner_decides_and_the_flag_stays(enabled, store, importer, verifier):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-dec", "XS")
    assert record_payment("aclr-dec", invoice, transfer(invoice, "UTR-DEC", now())) == "paid"
    (exception,) = exceptions(invoice)
    other = enrolled(verifier, "aclr-dec-other")
    assert resolve(importer, exception["id"], "confirmed", who=other)["result"] == "not_owner"
    assert resolve(importer, exception["id"], "not_this_invoice")["result"] == "payment_recorded"
    assert resolve(importer, exception["id"], "confirmed")["result"] == "resolved"
    assert resolve(importer, exception["id"], "confirmed")["result"] == "already_resolved"
    assert exceptions(invoice) == [exception] and exception["authorization"] == "none"  # the row is untouched


def test_no_alert_no_record(enabled, store, importer):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-alert", "XT")
    before = books(invoice)
    with fixture_db() as conn:
        conn.execute("ALTER TABLE public.system_alerts ADD CONSTRAINT test_no_alert CHECK (context ->> 'invoice_id' "
                     "IS DISTINCT FROM '%s') NOT VALID" % invoice)
    try:
        with pytest.raises(psycopg.errors.CheckViolation):
            report(importer, invoice, transfer(invoice, "UTR-ALERT", now()))
        with pytest.raises(psycopg.errors.CheckViolation):
            record_payment("aclr-alert", invoice, transfer(invoice, "UTR-ALERT", now()))
    finally:
        with fixture_db() as conn:
            conn.execute("ALTER TABLE public.system_alerts DROP CONSTRAINT test_no_alert")
    assert exceptions(invoice) == [] and books(invoice) == before
