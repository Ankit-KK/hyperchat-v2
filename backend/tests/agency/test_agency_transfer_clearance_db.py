"""The owner's clearance before an agency transfer, and the record of a transfer that really happened, on PostgreSQL.
Only the recorded owner clears, with a passkey, for 24 hours and for exactly the invoice, amount and verified details; a
transfer without a full proof is recorded as an exception, never hidden and never paid twice.

Agencies, verifications, switches, bank evidence and past times are written TEST-ONLY, as the owner."""

import secrets
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest
from psycopg.types.json import Jsonb

from tests.agency.test_agency_invoicing_db import ADMIN_INV, INV, balance, store  # noqa: F401 (store: the fixture)
from tests.agency.test_agency_payment_safeguards_db import books, payable
from tests.agency.test_agency_payout_countries_db import country, relocate
from tests.agency.test_agency_payments_db import (  # noqa: F401 (_forget_switches, enabled: fixtures)
    _forget_switches,
    approved,
    direct_payment,
    enabled,
    payments_switch,
    verified,
)
from tests.agency.test_agency_portal_db import AGENCY as AGENCY_SITE
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture `enabled` needs)
from tests.integration import db, fixture_db, requires_db
from tests.payments.safeguard_standin import AGENCY, standin_sql
from tests.payments.test_ledger_settlement_db import importer, record_owner  # noqa: F401 (importer: the recorded owner)
from tests.payments.test_payout_batches_db import forget_approvers
from tests.stepup.test_audit_record_rights_db import RUNTIME
from tests.stepup.test_stepup_db import enrolled, grant, verifier  # noqa: F401 (verifier: importer's fixture)

pytestmark = requires_db
INDIA = ZoneInfo("Asia/Kolkata")
CLEAR = "SELECT public.agency_invoice_clear(%s)"
REPORT = "SELECT public.agency_transfer_report(%s, %s)"
RESOLVE = "SELECT public.agency_transfer_exception_resolve(%s, %s)"
CHECK = "SELECT public.agency_invoice_clearance_check(%s)"
NOTE = "SELECT public.agency_clearance_ends_note()"
RECORD = ("SELECT o_result FROM public.agency_invoice_payment_record(%s, %s, %s, 'bank_transfer', %s, NULL, NULL, "
          "%s, %s)")
CORRECT = ("SELECT o_result FROM public.agency_invoice_payment_correct(%s, %s, %s, %s, 'bank_transfer', %s, "
           "'typed twice', NULL, NULL, %s, %s)")
DECIDE = "SELECT o_result FROM public.agency_invoice_decide(%s, %s, 'invalidate', 'issued in error')"
MINUTE = timedelta(minutes=1)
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


def clear_values(invoice: str) -> dict:
    """What the owner's passkey signs for a clearance."""
    number, verification = rows(
        "SELECT i.invoice_number, (SELECT v.id::text FROM public.agency_payee_verifications v WHERE v.agency_id = "
        "i.agency_id ORDER BY v.verified_at DESC, v.id DESC LIMIT 1) FROM public.agency_invoices i WHERE i.id = %s",
        invoice)[0]
    return {**facts(invoice), "invoice_number": number, "payee_verification": verification}


def clear(owner, invoice: str, *, who=None, between=None, **signed) -> dict:  # noqa: F811
    return owner.present("agency.invoice.clear", f"agency-invoice:{invoice}", {**clear_values(invoice), **signed},
                         lambda conn: conn.execute(CLEAR, (invoice,)).fetchone()[0], between, who)


def transfer(invoice: str, reference: str, at: datetime | None, **kw) -> dict:
    """A bank transfer as its evidence shows it, in whole minutes. at=None: the evidence shows only the day (today)."""
    known = facts(invoice)
    return {"currency": known["currency"], "amount_minor": known["amount_minor"], "reference": reference,
            "paid_on": (at or datetime.now(UTC)).astimezone(INDIA).date().isoformat(),
            "transferred_at": int(at.timestamp()) // 60 * 60 if at else None, "reason": "seen on the bank statement",
            "documents": [document()], "corrects": None, **kw}


def report(owner, invoice: str, record: dict, *, who=None, **signed) -> dict:  # noqa: F811
    params = {**record, "agency": facts(invoice)["agency"], "documents": signed_documents(record["documents"]),
              **signed}
    return owner.present("agency.transfer.report", f"agency-invoice:{invoice}", params,
                         lambda conn: conn.execute(REPORT, (invoice, Jsonb(record))).fetchone()[0], who=who)


def record_payment(owner, invoice: str, t: dict, *, corrects: str | None = None, unsigned: bool = False,  # noqa: F811
                   zone: str = "UTC", **signed) -> str:
    """The payment record, or the correction of a voided one, as an administrator signs it (here the owner, who is one).
    unsigned: without a passkey, as stepup_enforcement 'draft' still allows."""
    at = datetime.fromtimestamp(t["transferred_at"], UTC) if t["transferred_at"] is not None else None
    evidence = (at, Jsonb(t["documents"]))

    def call(conn) -> str:
        conn.execute("SELECT set_config('TimeZone', %s, true)", (zone,))
        args = ((invoice, owner.uid, corrects, t["paid_on"], t["reference"], *evidence) if corrects else
                (invoice, owner.uid, t["paid_on"], t["reference"], *evidence))
        return conn.execute(CORRECT if corrects else RECORD, args).fetchone()[0]
    if unsigned:
        with db() as conn, conn.transaction():
            return call(conn)
    params = {"method": "bank_transfer", "reference": t["reference"], "paid_on": t["paid_on"],
              "transferred_at": t["transferred_at"], "documents": signed_documents(t["documents"]),
              **({"corrects": corrects} if corrects else {}), **signed}
    return owner.present("agency.invoice.payment.correct" if corrects else "agency.invoice.pay",
                         f"agency-invoice:{invoice}", params, call)


def void(owner, invoice: str) -> str:  # noqa: F811
    """The live payment is voided; its id."""
    paid = rows("SELECT p.id::text FROM public.agency_invoice_payments p WHERE p.invoice_id = %s "
                "ORDER BY p.recorded_at DESC LIMIT 1", invoice)[0][0]
    with db() as conn:
        assert conn.execute("SELECT o_result FROM public.agency_invoice_payment_void(%s, %s, 'on the wrong invoice')",
                            (invoice, owner.uid)).fetchone()[0] == "voided"
    return paid


def resolve(owner, exception: str, outcome: str, /, *, who=None, between=None, **signed) -> dict:  # noqa: F811
    invoice, currency, amount, reference = rows(
        "SELECT invoice_id::text, currency, amount_minor, reference FROM public.agency_transfer_exceptions "
        "WHERE id = %s", exception)[0]
    body = {"outcome": outcome, "reason": "checked with the bank", "documents": [document()]}
    params = {**body, "documents": signed_documents(body["documents"]), "invoice": invoice, "currency": currency,
              "agency": facts(invoice)["agency"], "amount_minor": amount, "reference": reference, **signed}
    return owner.present("agency.transfer.exception.resolve", f"agency-transfer-exception:{exception}", params,
                         lambda conn: conn.execute(RESOLVE, (exception, Jsonb(body))).fetchone()[0], between, who)


def exceptions(invoice: str) -> list[dict]:
    return [r[0] for r in rows("SELECT to_jsonb(e) FROM public.agency_transfer_exceptions e WHERE e.invoice_id = %s "
                               "ORDER BY e.recorded_at, e.id", invoice)]


def events(invoice: str) -> list[str]:
    """What the audit log of this invoice says since it was approved."""
    return [r[0] for r in rows("SELECT action FROM public.agency_invoice_events WHERE invoice_id = %s AND action "
                               "NOT IN ('submitted', 'under_review', 'approved') ORDER BY id", invoice)]


def ends(invoice: str) -> list[str]:
    return [r[0] for r in rows("SELECT n.kind FROM public.agency_invoice_clearance_ends n JOIN "
                               "public.agency_invoice_clearances c ON c.id = n.clearance_id WHERE c.invoice_id = %s "
                               "ORDER BY n.recorded_at, n.id", invoice)]


def alerts(invoice: str) -> list[tuple]:
    return rows("SELECT severity, context ->> 'kind' FROM public.system_alerts WHERE context ->> 'invoice_id' = %s "
                "ORDER BY created_at, id", invoice)


def state(invoice: str) -> str:
    return rows("SELECT state FROM public.agency_invoices WHERE id = %s", invoice)[0][0]


def at_time(table: str, column: str, where: str, value: datetime) -> None:
    """TEST-ONLY: this append-only row was written at `value`."""
    with fixture_db() as conn, conn.transaction():
        conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER USER")
        assert conn.execute(f"UPDATE public.{table} SET {column} = %s WHERE {where}", (value,)).rowcount == 1
        conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER USER")


def move_clearance(invoice: str, start: datetime) -> None:
    """TEST-ONLY: the clearance was given at `start`, for 24 hours, by an owner who was recorded before that."""
    policy, recorded = rows("SELECT r.id, r.effective_from FROM public.ledger_payout_approval_policy r JOIN "
                            "public.agency_invoice_clearances c ON c.approver_policy_id = r.id WHERE c.invoice_id = %s",
                            invoice)[0]
    if recorded > start:
        at_time("ledger_payout_approval_policy", "effective_from", f"id = {policy}", start - MINUTE)
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.agency_invoice_clearances DISABLE TRIGGER USER")
        assert conn.execute("UPDATE public.agency_invoice_clearances SET valid_from = %s, valid_until = %s "
                            "WHERE invoice_id = %s", (start, start + timedelta(hours=24), invoice)).rowcount == 1
        conn.execute("ALTER TABLE public.agency_invoice_clearances ENABLE TRIGGER USER")


def bank_details_verified_again(agency: str, local: str, at: datetime) -> None:
    """TEST-ONLY: at `at`; the verification before it two days earlier."""
    verified(agency, local)
    newest = rows("SELECT id::text FROM public.agency_payee_verifications WHERE agency_id = %s "
                  "ORDER BY verified_at DESC, id DESC LIMIT 1", agency)[0][0]
    at_time("agency_payee_verifications", "verified_at", f"agency_id = '{agency}' AND id <> '{newest}'",
            at - timedelta(days=2))
    at_time("agency_payee_verifications", "verified_at", f"id = '{newest}'", at)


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
    """Cleared by the owner ten minutes ago."""
    assert clear(owner, invoice)["result"] == "cleared"
    move_clearance(invoice, now() - 10 * MINUTE)


def now() -> datetime:
    return rows("SELECT clock_timestamp()")[0][0]


@contextmanager
def missing(entry: str):
    """TEST-ONLY: inside `enabled`, which holds the stand-in with an empty list: this entry is missing meanwhile."""
    with fixture_db() as conn:
        conn.execute(standin_sql(AGENCY, f"ARRAY['{entry}']"))
    try:
        yield
    finally:
        with fixture_db() as conn:
            conn.execute(standin_sql(AGENCY))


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
    """As the owner of the tables, whom no right stops. Every new row is whole and differs from a real one only where it
    must, so what refuses it is the rule named beside it."""
    _, _, valid = invoice_of(enabled, "aclr-dir1", "XM")
    _, _, over = invoice_of(enabled, "aclr-dir2", "XN")
    _, _, told = invoice_of(enabled, "aclr-dir3", "XO")
    _, _, open_ = invoice_of(enabled, "aclr-dir4", "XP")
    assert clear(importer, valid)["result"] == clear(importer, over)["result"] == "cleared"
    move_clearance(over, now() - timedelta(hours=25))
    with db() as conn:
        conn.execute(NOTE)
    for n, invoice in enumerate((told, open_)):
        assert report(importer, invoice, transfer(invoice, f"UTR-DIRECT{n}", now()))["result"] == "reported"
    decided, undecided = exceptions(told)[0]["id"], exceptions(open_)[0]["id"]
    assert resolve(importer, decided, "confirmed")["result"] == "resolved"
    clearance, until = rows("SELECT id::text, valid_until::text FROM public.agency_invoice_clearances WHERE invoice_id = %s",
                            valid)[0]
    ended = rows("SELECT id::text FROM public.agency_invoice_clearances WHERE invoice_id = %s", over)[0][0]
    a_day = {"valid_until": (now() + timedelta(hours=25)).isoformat()}
    new = {
        "agency_invoice_clearances": [
            (f"id = '{clearance}'", {"attempt": 2, "bank_remark": "TESTONLY01", **more}, "not the one who gave the passkey")
            for more in ({}, a_day)],
        "agency_invoice_clearance_ends": [
            (f"clearance_id = '{ended}'", {"clearance_id": clearance, "ended_at": until}, "never by this row"),
            (f"clearance_id = '{ended}'", {"kind": "released"}, "never by this row")],
        "agency_transfer_exceptions": [
            (f"id = '{undecided}'", {"reference": "UTR-DIRECT9", "reference_key": "UTR-DIRECT9"}, "passkey")],
        "agency_transfer_exception_resolutions": [
            (f"exception_id = '{decided}'", {"exception_id": undecided}, "not the one who gave the passkey")]}
    column = {"agency_invoice_clearances": "invoice_id", "agency_invoice_clearance_ends": "clearance_id",
              "agency_transfer_exceptions": "invoice_id", "agency_transfer_exception_resolutions": "exception_id"}
    assert new.keys() == column.keys() == set(TABLES)
    before = [rows(f"SELECT to_jsonb(t) FROM public.{t} t ORDER BY id") for t in TABLES]
    for table in TABLES:
        for where, other, refusal in new[table]:
            with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match=refusal):
                conn.execute(f"INSERT INTO public.{table} SELECT (jsonb_populate_record(r, "
                             f"%s || jsonb_build_object('id', gen_random_uuid()))).* FROM public.{table} r WHERE {where}",
                             (Jsonb(other),))
        for sql in (f"UPDATE public.{table} SET {column[table]} = {column[table]}", f"DELETE FROM public.{table}",
                    f"TRUNCATE public.{table} CASCADE"):
            with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
                conn.execute(sql)
        for role in RUNTIME:
            held = rows("SELECT p FROM unnest(ARRAY['INSERT', 'UPDATE', 'DELETE', 'TRUNCATE']) p "
                        "WHERE has_table_privilege(%s, %s, p)", role, f"public.{table}")
            assert held == [], (table, role)
    with pytest.raises(psycopg.errors.CheckViolation):  # the table's own rule, with every trigger off
        at_time("agency_invoice_clearances", "valid_until", f"id = '{clearance}'", now() + timedelta(hours=25))
    assert [rows(f"SELECT to_jsonb(t) FROM public.{t} t ORDER BY id") for t in TABLES] == before


def test_only_the_owners_passkey_lets_a_row_in(enabled, store, importer, verifier):  # noqa: F811
    """The table guard has one text for all its conditions. Here each row is whole and its passkey approval is of this
    very transaction, so only the signer differs: the recorded owner's row goes in (and is rolled back), another
    administrator's is refused."""
    _, _, valid = invoice_of(enabled, "aclr-row1", "XM")
    _, _, told = invoice_of(enabled, "aclr-row2", "XN")
    _, _, open_ = invoice_of(enabled, "aclr-row3", "XO")
    assert clear(importer, valid)["result"] == "cleared"
    for n, invoice in enumerate((told, open_)):
        assert report(importer, invoice, transfer(invoice, f"UTR-ROW{n}", now()))["result"] == "reported"
    decided, undecided = exceptions(told)[0], exceptions(open_)[0]
    assert resolve(importer, decided["id"], "confirmed")["result"] == "resolved"
    other = enrolled(verifier, "aclr-row-other")
    body = {"reason": "checked with the bank", "documents": signed_documents([document()])}
    cases = [
        ("agency_invoice_clearances", "cleared_by", f"invoice_id = '{valid}'",
         {"attempt": 2, "bank_remark": "HC0123456789"},
         ("agency.invoice.clear", f"agency-invoice:{valid}", clear_values(valid))),
        ("agency_transfer_exception_resolutions", "actor_user_id", f"exception_id = '{decided['id']}'",
         {"exception_id": undecided["id"]},
         ("agency.transfer.exception.resolve", f"agency-transfer-exception:{undecided['id']}",
          {**body, **facts(open_), "outcome": "confirmed", "invoice": open_, "reference": undecided["reference"]}))]
    for table, actor, where, change, (action, target, params) in cases:
        for (uid, sid, auth), is_owner in (((importer.uid, importer.sid, importer.auth), True), (other, False)):
            g = grant(verifier, uid, sid, auth, {"action": action, "target": target, "params": params})
            with fixture_db() as conn, conn.transaction(force_rollback=True):
                assert conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)", (
                    g["grant_id"], uid, sid, g["action"], g["target"], g["params_hash"])).fetchone()[0] == "ok"
                claimed = conn.execute("SELECT public.stepup_authorize(%s, %s, %s, %s)::text",
                                       (action, target, Jsonb(params), f"{table}.insert")).fetchone()[0]
                insert = (f"INSERT INTO public.{table} SELECT (jsonb_populate_record(r, %s || jsonb_build_object("
                          f"'id', gen_random_uuid()))).* FROM public.{table} r WHERE {where}")
                row = Jsonb({**change, actor: uid, "grant_id": claimed})
                if is_owner:
                    assert conn.execute(insert, (row,)).rowcount == 1, table
                else:
                    with pytest.raises(psycopg.errors.InsufficientPrivilege,
                                       match="not the one who gave the passkey"), conn.transaction():
                        conn.execute(insert, (row,))


@pytest.mark.parametrize("case, answer", [
    ("no owner recorded", "owner_unset"), ("owner switched off", "owner_inactive"),
    ("session ended", "step_up_required")])
def test_without_a_recorded_active_and_signed_in_owner_nobody_clears_or_decides(enabled, store, importer,  # noqa: F811
                                                                                 case, answer):
    """The passkey was given before; the owner step of 0124 decides when it is used."""
    _, _, invoice = invoice_of(enabled, "aclr-no" + case[:2], "XQ")
    _, _, told = invoice_of(enabled, "aclr-nx" + case[:2], "XR")
    assert report(importer, told, transfer(told, "UTR-NO" + case[:2].upper(), now()))["result"] == "reported"
    (exception,) = exceptions(told)

    def end() -> None:
        if case == "no owner recorded":
            return forget_approvers()
        with fixture_db() as conn:
            conn.execute("UPDATE public.sessions SET revoked_at = now() WHERE id = %s" if case == "session ended" else
                         "UPDATE public.users SET is_active = false WHERE id = %s",
                         (importer.sid if case == "session ended" else importer.uid,))

    def back() -> None:
        if case == "no owner recorded":
            return record_owner(importer.uid)
        with fixture_db() as conn:
            conn.execute("UPDATE public.sessions SET revoked_at = NULL WHERE id = %s", (importer.sid,))
            conn.execute("UPDATE public.users SET is_active = true WHERE id = %s", (importer.uid,))
    assert clear(importer, invoice, between=end)["result"] == answer
    back()
    assert resolve(importer, exception["id"], "confirmed", between=end)["result"] == answer
    assert rows("SELECT count(*) FROM public.agency_invoice_clearances WHERE invoice_id = %s", invoice)[0][0] == 0
    assert rows("SELECT count(*) FROM public.agency_transfer_exception_resolutions WHERE exception_id = %s",
                exception["id"])[0][0] == 0


def test_a_clearance_is_not_given_while_payments_are_closed(enabled, store, importer):  # noqa: F811
    """It would let money leave: neither with the switch off nor while a safeguard is missing; and a clearance given
    before does not say yes meanwhile."""
    _, _, invoice = invoice_of(enabled, "aclr-closed", "XS")
    _, _, known = invoice_of(enabled, "aclr-closed2", "XT")
    cleared(importer, known)
    with missing("payment_evidence"):
        assert clear(importer, invoice)["result"] == "payments_disabled"
        with db() as conn:
            assert conn.execute(CHECK, (known,)).fetchone()[0]["result"] == "payments_disabled"
    payments_switch(False)
    assert clear(importer, invoice)["result"] == "payments_disabled"
    with db() as conn:
        assert conn.execute(CHECK, (known,)).fetchone()[0]["result"] == "payments_disabled"
    assert rows("SELECT count(*) FROM public.agency_invoice_clearances WHERE invoice_id = %s", invoice)[0][0] == 0


def fail_condition(change: str, agency: str, code: str) -> None:
    """TEST-ONLY: from here on one payment condition of this agency fails. None of these ends a clearance already
    given (a revoked verification is a new row and would)."""
    if change in ("country_off", "currency_off"):
        country(code, change == "currency_off", ("USD",) if change == "currency_off" else ())
        return
    if change == "moved":  # the newest verification is for the country it was in
        relocate(agency, "XZ")
        return
    with fixture_db() as conn:
        if change in ("suspended", "closed"):  # closed without a closure record: no portal access
            conn.execute("UPDATE public.agencies SET status = %s WHERE id = %s", (change, agency))
            return
        affiliation = None  # a hold on the whole agency
        if change == "negative":  # a hold on the partnership only: its commission leaves the balance
            affiliation = conn.execute("SELECT affiliation_id FROM public.agency_commission_accruals WHERE "
                                       "agency_id = %s LIMIT 1", (agency,)).fetchone()[0]
        conn.execute("INSERT INTO public.agency_for_cause_holds (agency_id, affiliation_id, opened_by, note, "
                     "recorded_by) VALUES (%s, %s, 'owner', 'test hold', 'test')", (agency, affiliation))


@pytest.mark.parametrize("change, answer", [
    ("suspended", "agency_suspended"),
    ("hold", "for_cause_hold"),
    ("closed", "agency_closed"),
    ("moved", "agency_unverified"),
    ("country_off", "country_not_enabled"),
    ("currency_off", "currency_not_enabled"),
    ("negative", "negative_balance"),
])
def test_a_failed_condition_is_not_cleared_and_stops_one_already_cleared(enabled, store, importer,  # noqa: F811
                                                                         change, answer):
    """A transfer that happened anyway is recorded, so these two are where a failed condition stops the money."""
    _, agency, invoice = invoice_of(enabled, f"aclr-no-{change}", "XS")
    _, known_agency, known = invoice_of(enabled, f"aclr-known-{change}", "XT")
    cleared(importer, known)
    fail_condition(change, agency, "XS")
    fail_condition(change, known_agency, "XT")
    assert clear(importer, invoice)["result"] == answer
    assert rows("SELECT count(*) FROM public.agency_invoice_clearances WHERE invoice_id = %s", invoice)[0][0] == 0
    assert events(invoice) == []
    with db() as conn:
        assert conn.execute(CHECK, (known,)).fetchone()[0]["result"] == answer


@pytest.mark.parametrize("change", ["bank", "approver"])
def test_a_change_ends_it_and_the_old_value_does_not_bring_it_back(enabled, store, importer, verifier,  # noqa: F811
                                                                   change):
    _, agency, invoice = invoice_of(enabled, f"aclr-ch-{change}", "XN")
    cleared(importer, invoice)
    with db() as conn:
        assert conn.execute(CHECK, (invoice,)).fetchone()[0]["result"] == "ok"
    if change == "bank":
        verified(agency, "aclr-ch-bank2")  # the same details, verified again
    else:
        record_owner(enrolled(verifier, "aclr-ch-other")[0])
        record_owner(importer.uid)  # and back
    with db() as conn:
        assert conn.execute(CHECK, (invoice,)).fetchone()[0]["result"] == "clearance_changed"
    # authorized is what was authorized when the money left: five minutes ago it was
    assert record_payment(importer, invoice, transfer(invoice, f"UTR-CH-{change}", now() - 5 * MINUTE)) == "paid"
    assert exceptions(invoice) == []


def test_a_transfer_after_a_change_of_the_approver_is_not_authorized(enabled, store, importer, verifier):  # noqa: F811
    """Also after changing back. The bank details have this case in test_a_bank_time_is_a_whole_minute."""
    _, _, invoice = invoice_of(enabled, "aclr-appr", "XK")
    cleared(importer, invoice)
    other = enrolled(verifier, "aclr-appr-other")[0]
    record_owner(other)
    record_owner(importer.uid)
    first, changed, back = (r[0] for r in rows("SELECT id FROM public.ledger_payout_approval_policy WHERE "
                                               "approver_user_id IN (%s, %s) ORDER BY id", importer.uid, other))
    for row, minutes in ((first, 20), (changed, 5), (back, 4)):
        at_time("ledger_payout_approval_policy", "effective_from", f"id = {row}", now() - minutes * MINUTE)
    assert record_payment(importer, invoice, transfer(invoice, "UTR-APPR", now() - 2 * MINUTE)) == "paid"
    assert [(e["authorization"], e["failed_checks"]) for e in exceptions(invoice)] == [("none", ["outside_clearance"])]


def test_an_owner_recorded_after_the_clearance_is_not_the_one_who_gave_it(enabled, store, importer):  # noqa: F811
    """After a restore a later row can take the number of a lost one: nothing then shows who approved."""
    _, _, invoice = invoice_of(enabled, "aclr-number", "XK")
    cleared(importer, invoice)
    policy, start = rows("SELECT approver_policy_id, valid_from FROM public.agency_invoice_clearances WHERE invoice_id = %s",
                         invoice)[0]
    with db() as conn:
        assert conn.execute(CHECK, (invoice,)).fetchone()[0]["result"] == "ok"
    at_time("ledger_payout_approval_policy", "effective_from", f"id = {policy}", start + MINUTE)
    with db() as conn:
        assert conn.execute(CHECK, (invoice,)).fetchone()[0]["result"] == "clearance_changed"
        conn.execute(NOTE)
    assert rows("SELECT n.kind, n.ended_at FROM public.agency_invoice_clearance_ends n JOIN "
                "public.agency_invoice_clearances c ON c.id = n.clearance_id WHERE c.invoice_id = %s", invoice) == [
                    ("changed", start)]
    assert record_payment(importer, invoice, transfer(invoice, "UTR-NUMBER", now() - 2 * MINUTE)) == "paid"
    assert [(e["authorization"], e["failed_checks"]) for e in exceptions(invoice)] == [("none", ["outside_clearance"])]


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
    assert ends(invoice) == ["expired"] and events(invoice) == ["cleared", "clearance_expired"]
    assert rows("SELECT n.ended_at = c.valid_until, n.recorded_at > n.ended_at FROM "
                "public.agency_invoice_clearance_ends n JOIN public.agency_invoice_clearances c ON c.id = "
                "n.clearance_id WHERE c.invoice_id = %s", invoice) == [(True, True)]


def test_a_change_is_written_once_and_the_24_hours_add_nothing(enabled, store, importer):  # noqa: F811
    _, agency, invoice = invoice_of(enabled, "aclr-chrow", "XP")
    assert clear(importer, invoice)["result"] == "cleared" and events(invoice) == ["cleared"]
    move_clearance(invoice, now() - timedelta(hours=25))
    at = now() - timedelta(hours=3)
    bank_details_verified_again(agency, "aclr-chrow2", at)
    for _ in range(2):
        with db() as conn:
            conn.execute(NOTE)
    assert ends(invoice) == ["changed"] and events(invoice) == ["cleared", "clearance_changed"]
    assert rows("SELECT n.ended_at = %s, n.recorded_at > n.ended_at FROM public.agency_invoice_clearance_ends n JOIN "
                "public.agency_invoice_clearances c ON c.id = n.clearance_id WHERE c.invoice_id = %s", at,
                invoice) == [(True, True)]


def test_the_last_look_waits_for_the_first_full_minute_and_ends_before_the_last(enabled, store,  # noqa: F811
                                                                                 importer):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-look", "XL")
    assert clear(importer, invoice)["result"] == "cleared"

    def look(edge: str) -> str:
        while True:  # the answer belongs to one minute of the clock
            minute = now().replace(second=0, microsecond=0)
            start = {"begins in this minute": minute + timedelta(microseconds=1), "began with this minute": minute,
                     "ends in this minute": minute + MINUTE - timedelta(microseconds=1) - timedelta(hours=24),
                     "ends with this minute": minute + MINUTE - timedelta(hours=24)}[edge]
            move_clearance(invoice, start)
            with db() as conn:
                answer = conn.execute(CHECK, (invoice,)).fetchone()[0]["result"]
            if now().replace(second=0, microsecond=0) == minute:
                return answer
    assert look("begins in this minute") == "wait" and look("began with this minute") == "ok"
    assert look("ends in this minute") == "clearance_expired" and look("ends with this minute") == "ok"


# ── how a transfer is recorded ────────────────────────────────────────────

def test_a_cleared_transfer_with_its_time_is_paid_without_an_exception(enabled, store, importer):  # noqa: F811
    b, _, invoice = invoice_of(enabled, "aclr-good", "XQ")
    cleared(importer, invoice)
    assert invoice not in payable()
    assert record_payment(importer, invoice, transfer(invoice, "UTR-GOOD", now())) == "paid"
    assert exceptions(invoice) == [] and state(invoice) == "paid"
    assert rows("SELECT p.clearance_id = c.id, p.exception_id, p.failed_checks FROM public.agency_invoice_payments p "
                "JOIN public.agency_invoice_clearances c USING (invoice_id) WHERE p.invoice_id = %s",
                invoice) == [(True, None, [])]
    assert alerts(invoice) == [("info", "agency_payment_recorded")]  # the owner hears of every payment
    assert (balance(b)["paid_minor"], balance(b)["reserved_minor"]) == (3000, 0)


@pytest.mark.parametrize("record", ["voided", "corrected_then_voided"])
def test_the_last_look_after_a_voided_payment_says_it_was_recorded(enabled, store, importer, record):  # noqa: F811
    """A void does not say that the money came back: the invoice takes a correction, not a second transfer."""
    _, _, invoice = invoice_of(enabled, f"aclr-void{len(record)}", "XQ")
    cleared(importer, invoice)
    assert record_payment(importer, invoice, transfer(invoice, "UTR-VOID", now())) == "paid"
    paid = void(importer, invoice)
    if record == "corrected_then_voided":
        again = transfer(invoice, "UTR-VOID-2", now())
        assert record_payment(importer, invoice, again, corrects=paid) == "paid"
        void(importer, invoice)
    assert state(invoice) == "approved"
    with db() as conn:
        assert conn.execute(CHECK, (invoice,)).fetchone()[0]["result"] == "payment_recorded"


@pytest.mark.parametrize("end, seconds, minute, value", [
    ("start", 30, -1, "none"), ("start", 30, 0, "not_shown"), ("start", 30, 1, "shown"), ("start", 0, 0, "shown"),
    ("24 hours", 30, -1, "shown"), ("24 hours", 30, 0, "not_shown"), ("24 hours", 30, 1, "none"),
    ("24 hours", 0, 0, "none"),
    ("bank details", 30, -1, "shown"), ("bank details", 30, 0, "not_shown"), ("bank details", 30, 1, "none")])
def test_a_bank_time_is_a_whole_minute(enabled, store, importer, end, seconds, minute, value):  # noqa: F811
    """The clearance starts or ends `seconds` into a minute; the bank shows that minute, the one before or after."""
    local = f"aclr-m{end[0]}{seconds}{minute + 1}"
    _, agency, invoice = invoice_of(enabled, local, "XR")
    assert clear(importer, invoice)["result"] == "cleared"
    base = now().replace(second=0, microsecond=0) - timedelta(hours=1)
    edge = base + timedelta(seconds=seconds)
    move_clearance(invoice, edge - {"start": timedelta(0), "24 hours": timedelta(hours=24),
                                    "bank details": timedelta(hours=1)}[end])
    if end == "bank details":
        bank_details_verified_again(agency, local + "b", edge)
    t = transfer(invoice, "UTR-" + local.upper(), base + minute * MINUTE)
    assert record_payment(importer, invoice, {**t, "transferred_at": t["transferred_at"] + 1}) == "bad_request"
    assert record_payment(importer, invoice, t) == "paid"
    assert [e["authorization"] for e in exceptions(invoice)] == ([] if value == "shown" else [value])


def test_a_day_without_a_time_is_not_shown_and_an_uncleared_transfer_is_none(enabled, store, importer):  # noqa: F811
    _, _, known = invoice_of(enabled, "aclr-day", "XS")
    _, _, uncleared = invoice_of(enabled, "aclr-none", "XT")
    cleared(importer, known)
    assert record_payment(importer, known, transfer(known, "UTR-DAY", None)) == "paid"
    assert record_payment(importer, uncleared, transfer(uncleared, "UTR-NONE", now())) == "paid"
    found = [(e["authorization"], e["failed_checks"]) for i in (known, uncleared) for e in exceptions(i)]
    assert found == [("not_shown", ["time_not_shown"]), ("none", ["not_cleared"])]
    assert all(("error", "agency_transfer_exception") in alerts(i) for i in (known, uncleared))


def test_a_day_the_clearance_had_no_part_in_is_none_and_a_day_ahead_is_refused(enabled, store, importer):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-day2", "XM")
    cleared(importer, invoice)
    today = datetime.now(INDIA).date()
    ahead = transfer(invoice, "UTR-DAY2", None, paid_on=(today + timedelta(days=1)).isoformat())
    assert record_payment(importer, invoice, ahead) == "bad_request"
    assert report(importer, invoice, ahead)["result"] == "bad_request"
    before = transfer(invoice, "UTR-DAY2", None, paid_on=(today - timedelta(days=2)).isoformat())
    assert record_payment(importer, invoice, before) == "paid"
    assert [(e["authorization"], e["failed_checks"]) for e in exceptions(invoice)] == [("none", ["outside_clearance"])]


def test_a_later_suspension_is_stored_and_does_not_take_the_authorization_away(enabled, store, importer):  # noqa: F811
    _, agency, invoice = invoice_of(enabled, "aclr-susp", "XU")
    cleared(importer, invoice)
    t = transfer(invoice, "UTR-SUSP", now() - MINUTE)
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency,))
    assert record_payment(importer, invoice, t) == "paid"
    assert [(e["authorization"], e["failed_checks"]) for e in exceptions(invoice)] == [("shown", ["agency_suspended"])]


def test_evidence_is_needed_and_the_day_is_the_indian_one(enabled, store, importer):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-evid", "XV")
    t = transfer(invoice, "UTR-EVID", now())
    wrong_day = (datetime.fromisoformat(t["paid_on"]) - timedelta(days=1)).date().isoformat()
    ahead = now() + timedelta(minutes=5)
    for bad in ({**t, "documents": []}, {**t, "documents": [document()] * 2}, {**t, "paid_on": wrong_day},
                {**t, "documents": [document() for _ in range(21)]}, transfer(invoice, "UTR-EVID", ahead)):
        assert record_payment(importer, invoice, bad) == "bad_request"
        assert report(importer, invoice, bad)["result"] == "bad_request"
    assert (state(invoice), exceptions(invoice)) == ("approved", [])


# ── a report is never refused because payments are closed ─────────────────────────

def test_a_report_works_while_everything_is_closed_and_blocks_the_invoice(enabled, store, importer,  # noqa: F811
                                                                          verifier):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-rep", "XW")
    administrator = enrolled(verifier, "aclr-rep-admin")
    t = transfer(invoice, "UTR-REP", now())
    payments_switch(False)
    with missing("check_before_transfer"):
        assert record_payment(importer, invoice, t) == "payments_disabled"
        assert report(importer, invoice, t, who=administrator)["result"] == "reported"  # any administrator's passkey
    assert (state(invoice), [e["authorization"] for e in exceptions(invoice)]) == ("approved", ["none"])
    assert invoice not in payable() and clear(importer, invoice)["result"] == "transfer_reported"
    with db() as conn, conn.transaction():
        assert conn.execute(REPORT, (invoice, Jsonb(t))).fetchone()[0]["result"] == "step_up_required"


def test_a_report_and_its_later_payment_are_one_exception(enabled, store, importer):  # noqa: F811
    _, agency, invoice = invoice_of(enabled, "aclr-one", "XX")
    t = transfer(invoice, "UTR One 1", now())
    assert report(importer, invoice, t)["result"] == "reported"
    assert record_payment(importer, invoice, {**t, "documents": [document()]}) == "report_differs"
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency,))
    assert record_payment(importer, invoice, {**t, "reference": "utrone1"}) == "paid"  # the same reference
    (exception,) = exceptions(invoice)
    assert rows("SELECT exception_id::text, failed_checks FROM public.agency_invoice_payments WHERE invoice_id = %s",
                invoice) == [(exception["id"], ["not_cleared", "agency_suspended"])]
    kinds = [kind for _, kind in alerts(invoice)]
    assert kinds.count("agency_transfer_exception") == 2  # the report, and the check that failed only afterwards
    fixed = transfer(invoice, "UTR One 1", now(), corrects=exception["id"])
    assert report(importer, invoice, fixed)["result"] == "payment_recorded"  # the payment is corrected, not its report


def test_a_reported_transfer_is_settled_before_another_is_recorded(enabled, store, importer):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-other", "XO")
    t = transfer(invoice, "UTR-OTHER1", now())
    assert report(importer, invoice, t)["result"] == "reported"
    assert report(importer, invoice, t)["result"] == "already_reported" and len(exceptions(invoice)) == 1
    another = transfer(invoice, "UTR-OTHER2", now())
    assert record_payment(importer, invoice, another) == "transfer_reported"
    assert report(importer, invoice, another)["result"] == "reported"
    assert "already_paid" in exceptions(invoice)[1]["failed_checks"]  # the second transfer for this invoice
    assert record_payment(importer, invoice, another) == "already_paid"
    assert record_payment(importer, invoice, t) == "paid"


# ── one reference, one transfer ─────────────────────────────────────────

def holder(key: str) -> str:
    return rows("SELECT invoice_id::text FROM public.agency_invoice_payment_references WHERE reference_key = %s",
                key)[0][0]


@pytest.mark.parametrize("order", ["wrong first", "right first"])
def test_one_reference_on_two_invoices_blocks_both_until_the_owner_decides(enabled, store, importer,  # noqa: F811
                                                                             order):
    tag = order[0]
    key = f"UTR-TWICE-{tag.upper()}"
    _, _, first = invoice_of(enabled, f"aclr-ref1{tag}", "XK")
    _, _, second = invoice_of(enabled, f"aclr-ref2{tag}", "XL")
    at = now()
    mine = transfer(first, key, at)
    t = transfer(second, key.lower().replace("-", " - "), at)  # the same without its spaces and in capital letters
    assert report(importer, first, mine)["result"] == "reported"
    assert report(importer, second, t)["result"] == "reported"
    (one,), (two,) = exceptions(first), exceptions(second)
    assert "reference_conflict" in two["failed_checks"] and not {first, second} & set(payable())
    assert record_payment(importer, second, t) == record_payment(importer, first, mine) == "reference_conflict"
    assert rows("SELECT context ->> 'other_invoice_id' FROM public.system_alerts WHERE context ->> 'invoice_id' = %s",
                second) == [(first,)]  # one alert names both
    decisions = [(one["id"], "not_this_invoice"), (two["id"], "confirmed")]
    for exception, outcome in decisions if order == "wrong first" else decisions[::-1]:
        assert holder(key) == first  # it moves with the second decision, whichever that is
        assert resolve(importer, exception, outcome)["result"] == "resolved"
    assert holder(key) == second and first in payable() and second not in payable()
    assert record_payment(importer, second, t) == "paid" and state(first) == "approved"
    assert len(exceptions(first)) == len(exceptions(second)) == 1  # both reports stay


def test_one_transfer_belongs_to_one_invoice_or_to_none(enabled, store, importer, verifier):  # noqa: F811
    """The owner confirms both by mistake: the second answer is reference_conflict and nothing is stored, so the right
    decision is still possible. Neither invoice: the reference and both invoices are free."""
    other = enrolled(verifier, "aclr-two-admin")  # reports: the attempts of one administrator are limited
    made = []
    for n, key in ((1, "UTR-BOTH"), (2, "UTR-NEITHER")):
        pair = [invoice_of(enabled, f"aclr-two{n}{side}", "XN")[2] for side in "ab"]
        records = [transfer(invoice, key, now()) for invoice in pair]
        assert [report(importer, i, r, who=other)["result"] for i, r in zip(pair, records)] == ["reported"] * 2
        made.append((pair, records, [exceptions(i)[0]["id"] for i in pair]))
    (one, two), (t1, t2), (e1, e2) = made[0]
    assert resolve(importer, e1, "confirmed")["result"] == "resolved"
    assert resolve(importer, e2, "confirmed")["result"] == "reference_conflict"
    assert record_payment(importer, two, t2) == "reference_conflict"
    assert resolve(importer, e2, "not_this_invoice")["result"] == "resolved"
    assert record_payment(importer, one, t1) == "paid" and record_payment(importer, two, t2) == "reference_in_use"
    assert (state(one), state(two)) == ("paid", "approved") and two in payable()
    pair, _, ids = made[1]
    assert [resolve(importer, e, "not_this_invoice")["result"] for e in ids] == ["resolved"] * 2
    assert set(pair) <= set(payable())
    assert rows("SELECT 1 FROM public.agency_invoice_payment_references WHERE reference_key = 'UTR-NEITHER'") == []
    assert record_payment(importer, pair[1], transfer(pair[1], "UTR-NEITHER", now())) == "paid"


@pytest.mark.parametrize("value", ["shown", "not_shown"])
def test_a_wrong_report_never_ends_a_clearance(enabled, store, importer, value):  # noqa: F811
    """The decision says that the reported transfer was not this invoice's. The cleared one may still be on its way."""
    _, _, invoice = invoice_of(enabled, f"aclr-keep{value[0]}", "XK")
    cleared(importer, invoice)
    wrong = transfer(invoice, f"UTR-KEEP{value[0].upper()}", now() if value == "shown" else None)
    assert report(importer, invoice, wrong)["result"] == "reported"
    (exception,) = exceptions(invoice)
    assert exception["authorization"] == value
    assert resolve(importer, exception["id"], "not_this_invoice")["result"] == "resolved"
    remark = rows("SELECT bank_remark FROM public.agency_invoice_clearances WHERE invoice_id = %s", invoice)[0][0]
    for start, look, answer in ((now() - 10 * MINUTE, "ok", "already_cleared"),
                                (now() - timedelta(hours=25), "clearance_expired", "clearance_expired")):
        move_clearance(invoice, start)
        with db() as conn:
            seen = conn.execute(CHECK, (invoice,)).fetchone()[0]
            assert conn.execute(DECIDE, (invoice, importer.uid)).fetchone()[0] == "clearance_open"
        assert (seen["result"], seen["clearance"]["bank_remark"]) == (look, remark)
        assert clear(importer, invoice)["result"] == answer and invoice not in payable()
    real = transfer(invoice, f"UTR-REAL{value[0].upper()}", now() - timedelta(hours=2))
    assert record_payment(importer, invoice, real) == "paid"
    assert rows("SELECT p.failed_checks, p.exception_id, c.bank_remark FROM public.agency_invoice_payments p JOIN "
                "public.agency_invoice_clearances c ON c.id = p.clearance_id WHERE p.invoice_id = %s", invoice) == [
                    ([], None, remark)]  # shown: nothing is missing
    assert exceptions(invoice) == [exception]


@pytest.mark.parametrize("way", ["reported", "paid"])
@pytest.mark.parametrize("first, second", [("none", "none"), ("shown", "not_shown")])
def test_the_same_reference_never_comes_back_with_a_better_value(enabled, store, importer, first,  # noqa: F811
                                                                 second, way):
    """After `not_this_invoice` too, also where the refused report had a corrected reference in between."""
    _, _, invoice = invoice_of(enabled, f"aclr-back{first[:1]}{way[:1]}", "XL")
    cleared(importer, invoice)
    inside, reference = now(), f"UTR-BACK{first[:1]}{way[:1]}".upper()
    at = inside if first == "shown" else inside - timedelta(hours=1)
    assert report(importer, invoice, transfer(invoice, reference, at))["result"] == "reported"
    (old,) = exceptions(invoice)
    assert old["authorization"] == first
    if first == "none":
        fixed = transfer(invoice, reference + "-TYPO", at, corrects=old["id"])
        assert report(importer, invoice, fixed)["result"] == "reported"
    assert resolve(importer, exceptions(invoice)[-1]["id"], "not_this_invoice")["result"] == "resolved"
    again = transfer(invoice, reference.lower(), inside)
    if way == "reported":
        assert report(importer, invoice, again)["result"] == "reported"
    assert record_payment(importer, invoice, again) == "paid"
    newest = exceptions(invoice)[-1]
    assert newest["authorization"] == second and "corrected" in newest["failed_checks"] and newest["corrects"] is None


def test_a_payment_takes_only_an_exception_of_its_own_amount_and_currency(enabled, store, importer):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-same", "XM")
    before = books(invoice), exceptions(invoice)
    for other in ({"less": 1}, {"currency": "USD"}):
        with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="own exception"):
            direct_payment(conn, invoice, importer.uid, "UTR-SAME", **other)
    assert (books(invoice), exceptions(invoice)) == before
    with fixture_db() as conn:
        assert direct_payment(conn, invoice, importer.uid, "UTR-SAME")


def test_the_summary_shows_the_newest_exception(enabled, store, importer):  # noqa: F811
    """A random key has no order: the time decides. Five, so that the order of the keys is hardly right by chance."""
    _, _, invoice = invoice_of(enabled, "aclr-newest", "XN")
    corrects = None
    for n in range(5):
        told = report(importer, invoice, transfer(invoice, f"UTR-NEWEST{n}", now(), corrects=corrects))
        assert told["result"] == "reported"
        corrects = told["exception"]
        assert rows("SELECT public.agency_invoice_transfer_summary(%s) -> 'exception' ->> 'id'", invoice) == [(corrects,)]


def test_a_corrected_reference_lifts_no_block(enabled, store, importer):  # noqa: F811
    _, _, first = invoice_of(enabled, "aclr-lift1", "XP")
    _, _, second = invoice_of(enabled, "aclr-lift2", "XQ")
    _, _, third = invoice_of(enabled, "aclr-lift3", "XR")
    at = now()
    assert report(importer, first, transfer(first, "UTR-LIFT", at))["result"] == "reported"
    assert report(importer, second, transfer(second, "UTR-LIFT", at))["result"] == "reported"
    fixed = transfer(second, "UTR-LIFT-NEW", at, corrects=exceptions(second)[0]["id"])
    assert report(importer, second, fixed)["result"] == "reported"
    assert record_payment(importer, second, fixed) == "reference_conflict"  # the reason stays until the owner decides
    assert not {first, second} & set(payable()) and holder("UTR-LIFT") == first
    fixed = transfer(first, "UTR-LIFT-OWN", at, corrects=exceptions(first)[0]["id"])
    assert report(importer, first, fixed)["result"] == "reported"
    assert holder("UTR-LIFT") == first  # a correction frees nothing
    assert report(importer, third, transfer(third, "UTR-LIFT", at))["result"] == "reported"
    assert "reference_conflict" in exceptions(third)[0]["failed_checks"]


def test_a_reference_a_payment_once_held_stays_with_its_invoice(enabled, store, importer):  # noqa: F811
    """0106's rule, unchanged here: a void does not say that the transfer belongs to another invoice."""
    _, _, wrong = invoice_of(enabled, "aclr-held1", "XS")
    _, _, right = invoice_of(enabled, "aclr-held2", "XT")
    at = now()
    assert record_payment(importer, wrong, transfer(wrong, "UTR-HELD", at)) == "paid"
    void(importer, wrong)
    t = transfer(right, "UTR-HELD", at)
    assert report(importer, right, t)["result"] == "reported"
    assert resolve(importer, exceptions(right)[0]["id"], "confirmed")["result"] == "resolved"
    assert record_payment(importer, right, t) == "reference_other_invoice"
    assert holder("UTR-HELD") == wrong and state(right) == "approved" and right not in payable()


def test_a_second_real_transfer_for_a_paid_invoice_is_written_down_and_never_a_payment(enabled, store,  # noqa: F811
                                                                                        importer):  # noqa: F811
    b, _, invoice = invoice_of(enabled, "aclr-second", "XM")
    cleared(importer, invoice)
    assert record_payment(importer, invoice, transfer(invoice, "UTR-FIRST", now())) == "paid"
    before = books(invoice)["payments"], balance(b)
    assert report(importer, invoice, transfer(invoice, "UTR-SECOND", now()))["result"] == "reported"
    (exception,) = exceptions(invoice)
    assert "already_paid" in exception["failed_checks"] and state(invoice) == "paid"
    assert exception["authorization"] == "not_shown"  # the owner approved one transfer, and here are two
    assert (books(invoice)["payments"], balance(b)) == before


def test_a_transfer_for_an_invoice_that_is_not_approved_is_written_down_and_pays_nothing(enabled, store,  # noqa: F811
                                                                                             importer):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-dead", "XP")
    with db() as conn:
        assert conn.execute(DECIDE, (invoice, importer.uid)).fetchone()[0] == "decided"
    t = transfer(invoice, "UTR-DEAD", now())
    assert report(importer, invoice, t)["result"] == "reported"
    assert exceptions(invoice)[0]["failed_checks"] == ["not_cleared", "invoice_not_approved"]
    assert resolve(importer, exceptions(invoice)[0]["id"], "confirmed")["result"] == "resolved"
    assert record_payment(importer, invoice, t) == "invalid_state" and state(invoice) == "invalidated"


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
    assert resolve(importer, a["id"], "confirmed")["result"] == "already_corrected"  # only the newest is decided
    newest = exceptions(late)[-1]["id"]
    assert resolve(importer, newest, "confirmed")["result"] == "resolved"
    again = transfer(late, "UTR-FIX1", inside, corrects=newest)
    assert report(importer, late, again)["result"] == "already_resolved"


@pytest.mark.parametrize("way", ["corrected", "reported"])
@pytest.mark.parametrize("first, second", [("none", "none"), ("shown", "not_shown")])
def test_a_void_is_no_way_to_a_better_value(enabled, store, importer, first, second, way):  # noqa: F811
    _, _, invoice = invoice_of(enabled, f"aclr-void{first[:1]}{way[:1]}", "XL")
    cleared(importer, invoice)
    inside, reference = now(), f"UTR-VOID{first[:1]}{way[:1]}".upper()
    at = inside if first == "shown" else inside - timedelta(hours=1)
    assert record_payment(importer, invoice, transfer(invoice, reference, at)) == "paid"
    assert [e["authorization"] for e in exceptions(invoice)] == ([] if first == "shown" else ["none"])
    voided, told = void(importer, invoice), len(alerts(invoice))
    t = transfer(invoice, reference, inside)
    if way == "corrected":
        assert record_payment(importer, invoice, t, corrects=voided) == "paid"
    else:
        old = [e["id"] for e in exceptions(invoice)]
        assert report(importer, invoice, t)["result"] == ("payment_recorded" if old else "reported")
        if old:  # its exception stays the one record of it
            return
    newest = exceptions(invoice)[-1]
    assert newest["authorization"] == second and "corrected" in newest["failed_checks"]
    assert ("error", "agency_transfer_exception") in alerts(invoice)[told:]


def test_a_payment_with_an_open_exception_permits_nothing_further(enabled, store, importer):  # noqa: F811
    """`paid` says that money left, not that it was allowed: until the owner decides, no clearance, no release, no way back
    to payable, and the agency stays suspended. A void changes none of it, and the owner is told of it. Not even an agency in
    good standing makes it payable again."""
    _, agency, invoice = invoice_of(enabled, "aclr-stays", "XT")
    standing = rows("SELECT status FROM public.agencies WHERE id = %s", agency)[0][0]
    assert invoice in payable()
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency,))
    held = rows("SELECT to_jsonb(g), public.agency_funds_hold(g.id) FROM public.agencies g WHERE g.id = %s", agency)
    assert held[0][1] == "suspended"
    assert record_payment(importer, invoice, transfer(invoice, "UTR-STAYS", now())) == "paid"

    def nothing_moves() -> None:
        assert clear(importer, invoice)["result"] in ("invalid_state", "payment_recorded")
        with db() as conn:
            assert conn.execute("SELECT public.agency_invoice_clearance_release(%s, '{}'::jsonb) ->> 'result'",
                                (invoice,)).fetchone()[0] == "waiting_time_not_set"
            assert conn.execute(DECIDE, (invoice, importer.uid)).fetchone()[0] in ("invalid_transition", "payment_recorded")
        (one,) = exceptions(invoice)
        assert one["authorization"] == "none" and "agency_suspended" in one["failed_checks"]
        assert rows("SELECT count(*) FROM public.agency_transfer_exception_resolutions WHERE exception_id = %s",
                    one["id"]) == [(0,)]
        assert invoice not in payable()
        assert rows("SELECT to_jsonb(g), public.agency_funds_hold(g.id) FROM public.agencies g WHERE g.id = %s",
                    agency) == held
    nothing_moves()
    told = len(alerts(invoice))
    void(importer, invoice)
    assert alerts(invoice)[told:] == [("warning", "agency_payment_voided")]
    nothing_moves()
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = %s WHERE id = %s", (standing, agency))
    held = rows("SELECT to_jsonb(g), public.agency_funds_hold(g.id) FROM public.agencies g WHERE g.id = %s", agency)
    assert held[0][1] is None
    nothing_moves()


def test_only_the_owner_decides_and_the_flag_stays(enabled, store, importer, verifier):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-dec", "XS")
    assert record_payment(importer, invoice, transfer(invoice, "UTR-DEC", now())) == "paid"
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
            record_payment(importer, invoice, transfer(invoice, "UTR-ALERT", now()))
    finally:
        with fixture_db() as conn:
            conn.execute("ALTER TABLE public.system_alerts DROP CONSTRAINT test_no_alert")
    assert exceptions(invoice) == [] and books(invoice) == before


# ── what the passkey approved, and what it did not ─────────────────────────────

@pytest.mark.parametrize("correction", [False, True])
def test_a_payment_and_its_correction_are_for_exactly_the_signed_evidence(enabled, store, importer,  # noqa: F811
                                                                          correction):
    _, _, invoice = invoice_of(enabled, f"aclr-exact{int(correction)}", "XU")
    cleared(importer, invoice)
    reference = f"UTR-EXACT{int(correction)}"
    voided = None
    if correction:
        assert record_payment(importer, invoice, transfer(invoice, reference, now())) == "paid"
        voided = void(importer, invoice)
    t = {**transfer(invoice, reference, now()), "documents": [document(), document()]}
    one, two = signed_documents(t["documents"])
    before = books(invoice), exceptions(invoice)
    day_before = (datetime.fromisoformat(t["paid_on"]) - timedelta(days=1)).date().isoformat()
    for other in ({"paid_on": day_before}, {"transferred_at": t["transferred_at"] - 60}, {"transferred_at": None},
                  {"documents": [one]}, {"documents": [one, two, *signed_documents([document()])]},
                  {"documents": signed_documents([t["documents"][0], document()])}):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            record_payment(importer, invoice, t, corrects=voided, **other)
    without_time = {**t, "transferred_at": None}
    with pytest.raises(psycopg.errors.InsufficientPrivilege):  # signed with a time, stored without one
        record_payment(importer, invoice, without_time, corrects=voided, transferred_at=t["transferred_at"])
    assert (books(invoice), exceptions(invoice)) == before
    assert record_payment(importer, invoice, t, corrects=voided) == "paid"


NOBODY = "00000000-0000-0000-0000-000000000000"


def test_a_report_and_a_decision_are_for_exactly_the_signed_values(enabled, store, importer,  # noqa: F811
                                                                   verifier):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-exact2", "XT")
    t = transfer(invoice, "UTR-EXACT2", now())
    day_before = (datetime.fromisoformat(t["paid_on"]) - timedelta(days=1)).date().isoformat()
    reporter = enrolled(verifier, "aclr-exact2-admin")  # the attempts of one administrator are limited
    for other in ({"agency": NOBODY}, {"amount_minor": 2999}, {"currency": "USD"}, {"reference": "UTR-EXACT3"},
                  {"paid_on": day_before}, {"transferred_at": None}, {"transferred_at": t["transferred_at"] - 60},
                  {"reason": "another"}, {"documents": signed_documents([document()])}, {"corrects": 1}):
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="step-up"):
            report(importer, invoice, t, who=reporter, **other)
    assert exceptions(invoice) == [] == alerts(invoice)
    assert report(importer, invoice, t)["result"] == "reported"
    (exception,) = exceptions(invoice)
    for other in ({"invoice": NOBODY}, {"agency": NOBODY}, {"amount_minor": 2999}, {"currency": "USD"},
                  {"reference": "UTR-EXACT3"}, {"outcome": "not_this_invoice"}, {"reason": "another"},
                  {"documents": signed_documents([document()])}):
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="step-up"):
            resolve(importer, exception["id"], "confirmed", **other)
    assert rows("SELECT count(*) FROM public.agency_transfer_exception_resolutions WHERE exception_id = %s",
                exception["id"])[0][0] == 0
    assert resolve(importer, exception["id"], "confirmed")["result"] == "resolved"
    assert events(invoice) == ["transfer_reported", "transfer_decided"]


def test_a_payment_without_a_passkey_is_never_shown_as_authorized(enabled, store, importer):  # noqa: F811
    _, _, invoice = invoice_of(enabled, "aclr-unsigned", "XV")
    cleared(importer, invoice)
    assert record_payment(importer, invoice, transfer(invoice, "UTR-UNSIGNED", now()), unsigned=True) == "paid"
    assert [(e["authorization"], e["failed_checks"]) for e in exceptions(invoice)] == [("not_shown", ["not_signed"])]


@pytest.mark.parametrize("zone", ["UTC", "Asia/Kolkata", "America/Los_Angeles"])
def test_the_day_is_the_indian_one_in_every_session(enabled, store, importer, zone):  # noqa: F811
    """00:30 in India is the day before in the other two."""
    local = "aclr-z" + zone[:2].lower()
    _, _, invoice = invoice_of(enabled, local, "XW")
    at = now().astimezone(INDIA).replace(hour=0, minute=30, second=0, microsecond=0)
    at = at if at <= now() else at - timedelta(days=1)
    t = transfer(invoice, "UTR-" + local.upper(), at)
    wrong = {**t, "paid_on": (at.date() - timedelta(days=1)).isoformat()}
    assert record_payment(importer, invoice, wrong, zone=zone) == "bad_request"
    assert record_payment(importer, invoice, t, zone=zone) == "paid"


def test_a_payment_with_its_exception_still_needs_a_method(enabled, store, importer):  # noqa: F811
    """With the payment guard satisfied, the column's own rule is reached."""
    _, _, invoice = invoice_of(enabled, "aclr-null", "XP")
    with fixture_db() as conn, pytest.raises(psycopg.errors.NotNullViolation):
        direct_payment(conn, invoice, importer.uid, "UTR-NULL", method=None)
    assert exceptions(invoice) == []


# ── what else must hold ───────────────────────────────────────────────

def test_a_cleared_or_reported_invoice_is_not_invalidated(enabled, store, importer):  # noqa: F811
    _, _, known = invoice_of(enabled, "aclr-inv1", "XK")
    _, _, told = invoice_of(enabled, "aclr-inv2", "XL")
    cleared(importer, known)
    assert report(importer, told, transfer(told, "UTR-INV", now()))["result"] == "reported"
    direct = "UPDATE public.agency_invoices SET state = 'invalidated', decision_reason = 'x' WHERE id = %s"
    for invoice, answer in ((known, "clearance_open"), (told, "transfer_reported")):
        with db() as conn:
            assert conn.execute(DECIDE, (invoice, importer.uid)).fetchone()[0] == answer
        with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(direct, (invoice,))
        assert state(invoice) == "approved"


def test_the_hourly_job_has_one_right(enabled):  # noqa: F811
    note = "public.agency_clearance_ends_note()"
    may = [r for r in RUNTIME if rows("SELECT has_function_privilege(%s, %s, 'EXECUTE')", r, note)[0][0]]
    assert may == ["hyperchat_app"]  # the worker's own login


def test_the_hash_of_a_reason_cannot_be_guessed_and_a_missing_text_is_refused(enabled, store,  # noqa: F811
                                                                                 importer):  # noqa: F811
    found = []
    for n in (1, 2):
        _, _, invoice = invoice_of(enabled, f"aclr-why{n}", "XM")
        assert report(importer, invoice, transfer(invoice, f"UTR-WHY{n}", now()))["result"] == "reported"
        found.append(exceptions(invoice)[0])
    assert found[0]["reason"] == found[1]["reason"] and found[0]["reason_sha256"] != found[1]["reason_sha256"]
    for bad in (None, "", "   "):
        assert report(importer, invoice, transfer(invoice, "UTR-WHY3", now(), reason=bad))["result"] == "bad_request"
    assert resolve(importer, found[1]["id"], "confirmed")["result"] == "resolved"
    for table, where in (("agency_transfer_exceptions", f"id = '{found[1]['id']}'"),
                         ("agency_transfer_exception_resolutions", f"exception_id = '{found[1]['id']}'")):
        for column in ("reason", "reason_salt", "reason_sha256"):  # with every trigger off the table still refuses it
            with fixture_db() as conn, pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER USER")
                conn.execute(f"UPDATE public.{table} SET {column} = %s WHERE {where}", ("0" * 64,))


def test_the_administrators_see_everything_and_the_agency_nothing(enabled, store, importer):  # noqa: F811
    b, _, _, invoice, a, _ = approved(enabled, "aclr-list", "XN")
    t = transfer(invoice, "UTR-LIST", now())
    assert report(importer, invoice, t)["result"] == "reported"
    url = "/api/v1/admin/agency-transfer-exceptions"
    listed = a.get(url)
    assert listed.status_code == 200, listed.text
    (mine,) = [e for e in listed.json()["exceptions"] if e["invoice_id"] == invoice]
    assert (mine["reason"], mine["reference"], mine["authorization"]) == (t["reason"], "UTR-LIST", "none")
    assert mine["documents"] == t["documents"] and mine["resolution"] is None
    row = next(i for i in a.get(f"{ADMIN_INV}?state=all&limit=200").json()["invoices"] if i["id"] == invoice)
    assert row["clearance"] is None and row["exception"]["id"] == mine["id"]
    assert not {"reason", "reference", "documents"} & set(row["exception"])  # those only in the list above
    own = b.get(INV, headers=AGENCY_SITE).text
    assert not any(word in own for word in ("clearance", "exception", "UTR-LIST", t["reason"]))
    assert b.get(url).status_code in (401, 403)


def test_a_list_longer_than_the_page_takes_says_so(enabled, store, importer):  # noqa: F811
    _, _, _, invoice, a, _ = approved(enabled, "aclr-more", "XY")
    assert report(importer, invoice, transfer(invoice, "UTR-MORE", now()))["result"] == "reported"
    url = "/api/v1/admin/agency-transfer-exceptions"
    assert a.get(url).json()["more"] is False
    table = "public.agency_transfer_exceptions"

    def as_owner(sql: str) -> None:  # TEST-ONLY: copies of one report, past every trigger
        with fixture_db() as conn, conn.transaction():
            conn.execute(f"ALTER TABLE {table} DISABLE TRIGGER USER")
            conn.execute(sql, (invoice,))
            conn.execute(f"ALTER TABLE {table} ENABLE TRIGGER USER")

    as_owner(f"INSERT INTO {table} SELECT c.* FROM {table} x CROSS JOIN generate_series(1, 1000) g CROSS JOIN LATERAL "
             "jsonb_populate_record(x, jsonb_build_object('id', md5(x.id::text || g::text)::uuid, 'grant_id', NULL, "
             "'failed_checks', x.failed_checks || 'not_signed'::text)) c WHERE x.invoice_id = %s")
    try:
        answer = a.get(url).json()
        assert (len(answer["exceptions"]), answer["more"]) == (1000, True)
    finally:
        as_owner(f"DELETE FROM {table} WHERE invoice_id = %s AND grant_id IS NULL")
