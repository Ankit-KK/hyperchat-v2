"""SR-A2-1 and SR-A2-4 (migration 0138; owner 2026-12-23), against real PostgreSQL. A voided payment record
does not say that the money came back: an invoice that ever had a payment is never invalidated, so its commission can be
neither invoiced nor paid again. A void needs the payments switch, as the payment and the correction do.

Country rows, switch records, verifications and accruals are written TEST-ONLY, as the owner."""

import importlib.util
import pathlib
import threading

import psycopg
import pytest

from tests.agency.test_agency_commission_rates_db import admin_id
from tests.agency.test_agency_invoicing_db import ADMIN_INV, balance, claim, store, submit, upload  # noqa: F401 (store)
from tests.agency.test_agency_payment_correction_db import CORRECT_SQL, correct, paid_and_voided
from tests.agency.test_agency_payments_db import (  # noqa: F401 (_forget_switches, enabled: fixtures)
    PAYABLE,
    RECORD,
    _forget_switches,
    approved,
    enabled,
    pay,
    payments_switch,
    void,
)
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture `enabled` needs)
from tests.agency.test_agency_session_revocation_db import waiting_for_a_lock
from tests.agency.test_payee_list_entry_db import OTHERS, installed, listed
from tests.integration import acting_admin, db, fixture_db, requires_db
from tests.onboarding.conftest import set_enforcement
from tests.payments.test_ledger_db import LEDGER, as_role
from tests.stepup.test_admin_session_hold_db import ENDINGS, STRICTER, Later, expire, undone
from tests.stepup.test_audit_record_rights_db import RUNTIME, not_present
from tests.stepup.test_stepup_db import CONSUME, REFUSED, enrolled, grant, verifier  # noqa: F401 (verifier: fixture)

pytestmark = requires_db
DECIDE = "SELECT o_result FROM public.agency_invoice_decide(%s, %s, 'invalidate', 'issued in error')"
VOID = "SELECT o_result FROM public.agency_invoice_payment_void(%s, %s, 'entered twice')"
HAD_PAYMENT = "This invoice had a payment, so it cannot be invalidated, even after a void"
DIRECT = "UPDATE public.agency_invoices SET state = 'invalidated', decision_reason = 'x' WHERE id = %s RETURNING state"
LIST, ENTRY = "public.agency_payment_safeguards_missing()", "voided_payment_kept"
_VERSIONS = pathlib.Path(__file__).parents[3] / "database/migrations/versions"
_PATH = next(_VERSIONS.glob("*_agency_transfer_clearance.py"))  # the newest texts of 0138's four functions, and 0138's
_SPEC = importlib.util.spec_from_file_location("_kept_migration", _PATH)
M = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(M)


def invalidate(a, h, invoice: str):
    return a.post(f"{ADMIN_INV}/{invoice}/decision", headers=h,
                  json={"action": "invalidate", "reason": "issued in error"})


def books(invoice: str) -> dict:
    """Every stored row of this invoice's money and history, and its agency's balance."""
    queries = {
        "invoice": "SELECT to_jsonb(i) FROM public.agency_invoices i WHERE i.id = %s",
        "payments": "SELECT to_jsonb(p) FROM public.agency_invoice_payments p WHERE p.invoice_id = %s ORDER BY p.id",
        "voids": "SELECT to_jsonb(v) FROM public.agency_invoice_payment_voids v JOIN public.agency_invoice_payments p "
                 "ON p.id = v.payment_id WHERE p.invoice_id = %s ORDER BY p.id",
        "references": "SELECT to_jsonb(r) FROM public.agency_invoice_payment_references r "
                      "WHERE r.invoice_id = %s ORDER BY r.reference_key",
        "events": "SELECT to_jsonb(e) FROM public.agency_invoice_events e WHERE e.invoice_id = %s ORDER BY e.id",
        "balance": "SELECT to_jsonb(b) FROM public.agency_invoices i "
                   "CROSS JOIN LATERAL public.agency_invoice_balance(i.agency_id) b WHERE i.id = %s "
                   "ORDER BY b.currency"}
    with fixture_db() as conn:
        return {name: [r[0] for r in conn.execute(sql, (invoice,))] for name, sql in queries.items()}


def payable() -> list[str]:
    with as_role(LEDGER) as conn:
        return [r[0] for r in conn.execute(PAYABLE)]


def race(first: tuple, second: tuple, *, owner: bool = False) -> tuple:
    """`first` runs and stays open on one connection, `second` starts on another and must wait for it (seen in
    pg_blocking_pids), then `first` commits: both results. owner: `second` is a direct write as the tables' owner."""
    out = {}
    with db() as a, (fixture_db() if owner else db()) as b:
        def late():
            try:
                row = b.execute(*second).fetchone()
                out["second"] = row and row[0]
            except psycopg.Error as exc:
                out["second"] = type(exc)
        pid = b.execute("SELECT pg_backend_pid()").fetchone()[0]
        a.execute("BEGIN")
        done = a.execute(*first).fetchone()[0]
        worker = threading.Thread(target=late, daemon=True)
        worker.start()
        waiting_for_a_lock(pid)
        a.execute("COMMIT")
        worker.join(10)
    return done, out.get("second", "never finished")


# ── SR-A2-1 ───────────────────────────────────────────────────────────────────────

def test_a_commission_once_paid_is_never_claimable_or_payable_again(enabled, store):  # noqa: F811
    """The whole balance is on one invoice, so a second claim could only use the amount that was already paid."""
    b, headers, _, invoice, a, h = approved(enabled, "asafe-twice", "XV", eligible_minor=3000)
    assert invoice in payable()
    paid_and_voided(a, h, invoice)
    before = books(invoice)
    r = invalidate(a, h, invoice)
    again = submit(b, headers, claim(upload(enabled, b, headers), 3000, "asafe-twice-2"))
    assert (r.status_code, again.status_code) == (409, 422), (r.text, again.text)  # 422: nothing left to claim
    assert r.json() == {"error": HAD_PAYMENT}
    assert invoice not in payable()  # a payout that reads this list would pay it again
    assert books(invoice) == before
    assert (balance(b)["reserved_minor"], balance(b)["available_minor"]) == (3000, 0)


def test_several_payments_and_corrections_change_nothing_about_that(enabled, store):  # noqa: F811
    b, _, _, invoice, a, h = approved(enabled, "asafe-chain", "XW")
    voided = paid_and_voided(a, h, invoice)
    for reference in ("UTR0001", "UTR-SAFE-2", "UTR-SAFE-3"):
        r = correct(a, h, invoice, voided, reference)
        assert r.status_code == 201, r.text
        assert invalidate(a, h, invoice).json()["error"].startswith("This invoice cannot take")  # it is paid
        assert (balance(b)["paid_minor"], balance(b)["available_minor"]) == (3000, 7000)
        r = void(a, h, invoice)
        assert r.status_code == 200, r.text
        voided = r.json()["payment_id"]
        assert invalidate(a, h, invoice).json()["error"] == HAD_PAYMENT and invoice not in payable()
        assert (balance(b)["reserved_minor"], balance(b)["available_minor"]) == (3000, 7000)
    kept = books(invoice)
    assert (len(kept["payments"]), len(kept["voids"])) == (4, 4)  # every record stays


def test_an_invoice_that_never_had_a_payment_is_still_invalidated(enabled, store):  # noqa: F811
    b, _, _, invoice, a, h = approved(enabled, "asafe-plain", "XX")
    r = invalidate(a, h, invoice)
    assert r.status_code == 200 and r.json()["state"] == "invalidated", r.text
    assert (balance(b)["reserved_minor"], balance(b)["available_minor"]) == (0, 10000)


def test_no_direct_write_gets_around_it(enabled, store):  # noqa: F811
    """The table refuses the owner too; no runtime role may write any of these tables at all."""
    _, _, _, invoice, a, h = approved(enabled, "asafe-direct", "XY")
    voided = paid_and_voided(a, h, invoice)
    before = books(invoice)
    gone = ("DELETE FROM public.agency_invoice_payments WHERE id = %s",
            "DELETE FROM public.agency_invoice_payment_voids WHERE payment_id = %s")
    for sql, arg in ((DIRECT, invoice), *((sql, voided) for sql in gone)):
        with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql, (arg,))
    new_void = ("INSERT INTO public.agency_invoice_payment_voids (payment_id, reason, voided_by) "
                "SELECT %s, 'x', u.id FROM public.users u LIMIT 1")
    for role in (*RUNTIME, LEDGER):
        for sql, arg in ((DIRECT, invoice), (new_void, voided), *((sql, voided) for sql in gone)):
            with as_role(role) as conn:
                conn.execute("SET default_transaction_read_only = off")  # the missing right refuses, not readonly's default
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(sql, (arg,))
    assert books(invoice) == before


# ── SR-A2-4 ───────────────────────────────────────────────────────────────────────

def test_a_void_needs_the_payments_switch_and_a_refusal_changes_nothing(enabled, store):  # noqa: F811
    b, _, _, invoice, a, h = approved(enabled, "asafe-stop", "XV")
    assert pay(a, h, invoice).status_code == 201
    before = books(invoice)
    payments_switch(False)
    r = void(a, h, invoice)
    assert (r.status_code, r.json()["code"]) == (409, "payments_disabled"), r.text
    with db() as conn:  # the database's own answer, whatever the API's setting says
        assert conn.execute(VOID, (invoice, admin_id("asafe-stop-root"))).fetchone()[0] == "payments_disabled"
    with fixture_db() as conn:
        assert conn.execute("SELECT public.agency_finance_switch_on('payments')").fetchone()[0] is False  # still off
    assert books(invoice) == before
    payments_switch(True)  # the restore runbook's window: the record, its void and its correction, in that order
    r = void(a, h, invoice)
    assert r.status_code == 200, r.text
    assert correct(a, h, invoice, r.json()["payment_id"]).status_code == 201
    assert (balance(b)["paid_minor"], balance(b)["available_minor"]) == (3000, 7000)


# ── two connections at once ───────────────────────────────────────────────────────

def test_an_invalidation_and_a_payment_at_once_never_both_succeed(enabled, store):  # noqa: F811
    _, _, _, one, _, _ = approved(enabled, "asafe-race1", "XV")
    _, _, _, two, _, _ = approved(enabled, "asafe-race2", "XW")
    _, _, _, three, _, _ = approved(enabled, "asafe-race3", "XX")
    actor = admin_id("asafe-race1-root")
    assert race((RECORD, (one, actor, "UTR-RACE-1")), (DECIDE, (one, actor))) == ("paid", "invalid_transition")
    assert race((DECIDE, (two, actor)), (RECORD, (two, actor, "UTR-RACE-2"))) == ("decided", "invalid_state")
    assert race((RECORD, (three, actor, "UTR-RACE-3")), (DIRECT, (three,)), owner=True) == (
        "paid", psycopg.errors.InsufficientPrivilege)
    assert [(books(i)["invoice"][0]["state"], len(books(i)["payments"])) for i in (one, two, three)] == [
        ("paid", 1), ("invalidated", 0), ("paid", 1)]


def test_a_void_and_another_operation_at_once_keep_one_history(enabled, store):  # noqa: F811
    b, _, _, invoice, a, h = approved(enabled, "asafe-vrace", "XV")
    actor = admin_id("asafe-vrace-root")
    first = pay(a, h, invoice).json()["payment_id"]
    assert race((VOID, (invoice, actor)), (DECIDE, (invoice, actor))) == ("voided", "payment_recorded")
    fix = (CORRECT_SQL, (invoice, actor, first, "UTR0001", "typed twice"))
    assert race(fix, (VOID, (invoice, actor))) == ("paid", "voided")  # the void ends the correction's own record
    second = next(p["id"] for p in books(invoice)["payments"] if p["id"] != first)
    assert correct(a, h, invoice, second).status_code == 201
    assert race((VOID, (invoice, actor)), (VOID, (invoice, actor))) == ("voided", "invalid_state")
    third = next(p["id"] for p in books(invoice)["payments"] if p["id"] not in (first, second))
    assert correct(a, h, invoice, third).status_code == 201
    assert race((VOID, (invoice, actor)), (DIRECT, (invoice,)), owner=True) == (
        "voided", psycopg.errors.InsufficientPrivilege)
    kept = books(invoice)
    assert (kept["invoice"][0]["state"], len(kept["payments"]), len(kept["voids"])) == ("approved", 4, 4)
    assert (balance(b)["reserved_minor"], balance(b)["available_minor"]) == (3000, 7000)


# ── who may ask (0137's rules stay) ───────────────────────────────────────────────

def test_an_administrator_who_is_not_signed_in_can_neither_void_nor_invalidate(enabled, store):  # noqa: F811
    _, _, _, invoice, a, h = approved(enabled, "asafe-who", "XV")
    _, _, _, plain, _, _ = approved(enabled, "asafe-who2", "XW")
    assert pay(a, h, invoice).status_code == 201
    before = books(invoice), books(plain)
    for who in not_present("asafe-who"):
        with db() as conn:
            assert conn.execute(VOID, (invoice, who)).fetchone()[0] == "not_authorized", who
            assert conn.execute(DECIDE, (plain, who)).fetchone()[0] == "not_authorized", who
    assert (books(invoice), books(plain)) == before


def ended_while_it_waits(sql: str, invoice: str, change: str) -> str:
    """The function's answer when `change` ends its administrator while it waits for the invoice: its first check has
    passed by then."""
    who, got = acting_admin().user.id, []
    with fixture_db() as first, db() as conn:
        first.execute("BEGIN")
        first.execute("SELECT 1 FROM public.agency_invoices WHERE id = %s FOR UPDATE", (invoice,))
        second = Later(conn, lambda c: got.append(c.execute(sql, (invoice, who)).fetchone()[0]))
        second.blocked()
        if change in ENDINGS:
            with fixture_db() as other:
                other.execute(ENDINGS[change], (who,))
        else:
            expire(change, who)
        first.execute("COMMIT")
        assert second.done() is None
    return got[0]


def held_until_it_ends(sql: str, invoice: str, ending: str) -> str:
    """The function's answer; `ending` waits for its open transaction, which is taken back at the end."""
    who = acting_admin().user.id
    with fixture_db() as conn:
        with undone("hyperchat_app") as first:
            got = first.execute(sql, (invoice, who)).fetchone()[0]
            second = Later(conn, lambda c: c.execute(ENDINGS[ending], (who,)))
            second.blocked()
        assert second.done() is None
    return got


def test_both_functions_keep_the_session_protection_of_0137(enabled, store):  # noqa: F811
    _, _, _, paid, a, h = approved(enabled, "asafe-hold", "XV")
    _, _, _, plain, _, _ = approved(enabled, "asafe-hold2", "XW")
    assert pay(a, h, paid).status_code == 201
    before = books(paid), books(plain)
    for sql, invoice, answer in ((VOID, paid, "voided"), (DECIDE, plain, "decided")):
        for change in (*ENDINGS, "idle_expires_at", "absolute_expires_at"):
            assert ended_while_it_waits(sql, invoice, change) == "not_authorized", (sql, change)
        for ending in ENDINGS:
            assert held_until_it_ends(sql, invoice, ending) == answer, (sql, ending)
        for level in STRICTER:
            with db() as conn:
                conn.isolation_level = level
                with pytest.raises(psycopg.errors.InvalidTransactionState, match="READ COMMITTED"), conn.transaction():
                    conn.execute(sql, (invoice, acting_admin().user.id))
    assert (books(paid), books(plain)) == before


def test_a_passkey_is_still_needed_and_overrides_nothing(verifier, enabled, store):  # noqa: F811
    _, _, _, invoice, a, h = approved(enabled, "asafe-key", "XV")
    _, _, _, plain, _, _ = approved(enabled, "asafe-key2", "XW")
    assert pay(a, h, invoice).status_code == 201
    uid, sid, auth = enrolled(verifier, "asafe-key-pass")

    def attempt(sql: str, target: str, action: str | None = None, params: dict | None = None) -> str:
        with db() as conn, conn.transaction():
            if action:
                g = grant(verifier, uid, sid, auth, {"action": action, "target": f"agency-invoice:{target}",
                                                     "params": params})
                args = g["grant_id"], uid, sid, g["action"], g["target"], g["params_hash"]
                assert conn.execute(CONSUME, args).fetchone()[0] == "ok"
            return conn.execute(sql, (target, uid)).fetchone()[0]
    voiding = ("agency.invoice.payment.void", {"action": "void"})
    deciding = ("agency.invoice.decide", {"action": "invalidate"})
    before = books(invoice), books(plain)
    set_enforcement("active")
    try:
        for args in ((VOID, invoice), (VOID, invoice, *deciding), (DECIDE, plain), (DECIDE, plain, *voiding)):
            with pytest.raises(REFUSED):  # none, and one for something else
                attempt(*args)
        assert (books(invoice), books(plain)) == before
        payments_switch(False)
        assert attempt(VOID, invoice, *voiding) == "payments_disabled"  # the right one opens no switch
        payments_switch(True)
        assert attempt(VOID, invoice, *voiding) == "voided"
        assert attempt(DECIDE, invoice, *deciding) == "payment_recorded"  # and frees no paid commission
        assert attempt(DECIDE, plain, *deciding) == "decided"
    finally:
        set_enforcement("draft")
    assert (books(invoice)["invoice"][0]["state"], books(plain)["invoice"][0]["state"]) == ("approved", "invalidated")


# ── when `voided_payment_kept` leaves the list of missing safeguards, and when it comes back ──

FOUR = {"agency_invoice_decide": "uuid, uuid, text, text", "agency_invoice_payment_void": "uuid, uuid, text",
        "agency_invoices_guard": "", "agency_invoices_payable": "timestamptz"}
TRIGGERS = {"agency_invoices_guard": "agency_invoices",
            "agency_invoice_payments_append_only": "agency_invoice_payments",
            "agency_invoice_payments_append_only_truncate": "agency_invoice_payments"}
BACK = [*OTHERS, ENTRY]


def test_only_this_entry_is_gone_and_it_would_close_agency_payments_alone():
    assert listed([]) == OTHERS and ENTRY not in OTHERS  # the others still close them; each alone does (0123's tests)


@pytest.mark.parametrize("name", FOUR)
def test_the_entry_comes_back_with_an_older_text_of_one_function_and_without_it(name):
    assert listed([], (M.OLD_SQL[name],)) == BACK
    assert listed([], (M.OLD_SQL[name],), (M.NEW_SQL[name],)) == OTHERS
    assert listed([], (f"DROP FUNCTION public.{name}({FOUR[name]}) CASCADE",)) == BACK


@pytest.mark.parametrize("name", TRIGGERS)
def test_the_entry_comes_back_without_one_trigger(name):
    table = f"ALTER TABLE public.{TRIGGERS[name]}"
    assert listed([], (f"{table} DISABLE TRIGGER {name}",)) == BACK
    assert listed([], (f"{table} ENABLE REPLICA TRIGGER {name}",)) == BACK  # it no longer runs for an ordinary session
    assert listed([], (f"{table} ENABLE ALWAYS TRIGGER {name}",)) == OTHERS
    assert listed([], (f"DROP TRIGGER {name} ON public.{TRIGGERS[name]}",)) == BACK


def test_an_unknown_answer_keeps_the_entry_and_the_forbidden_form_would_lose_it():
    text = installed(LIST)
    start, end = text.index("|| CASE WHEN (SELECT count(*)") + 12, text.index("THEN ARRAY[]::text[] ELSE")
    whole = text[:start] + " NULL::boolean " + text[end:]  # the check as a whole
    assert listed([], text=whole) == BACK
    assert listed([], text=whole.replace("THEN ARRAY[]::text[] ELSE", "THEN")) == OTHERS
    one = text.replace("md5(p.prosrc) = f.body", "NULL::boolean")  # the proof of each function
    assert one != text and listed([], text=one) == BACK
