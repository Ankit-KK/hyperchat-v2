"""Partner Program item 12 (9005): the correction of a voided agency payment, against real PostgreSQL. A correction is a NEW
payment record linked to the voided one (neither it nor its void ever changes), for the same invoice and the same
reference only; a reference ever recorded stays bound to its invoice, and no reference is live twice, for every writer:
the definers' locks, the derived claim table and its triggers (checked here with the locks out of the way). The passkey
approval is bound to the correction. Voiding and correcting only record what an administrator did.

Country rows, switch records, verifications and accruals are written TEST-ONLY, as the owner."""

import threading

import psycopg
import pytest

from tests.agency.test_agency_commission_rates_db import admin_id
from tests.agency.test_agency_invoicing_db import ADMIN_INV, balance, store  # noqa: F401 (store: the fixture)
from tests.agency.test_agency_payments_db import _forget_switches, approved, enabled, pay, void  # noqa: F401
from tests.integration import db, fixture_db, requires_db
from tests.onboarding.conftest import set_enforcement
from tests.stepup.test_stepup_db import CONSUME, REFUSED, enrolled, grant, verifier  # noqa: F401

pytestmark = requires_db
CORRECT_SQL = ("SELECT o_result, o_payment_id::text FROM public.agency_invoice_payment_correct(%s, %s, %s, current_date, "
               "'bank_transfer', %s, %s, NULL, NULL)")


def correct(a, h, invoice: str, corrects: str, reference: str = "UTR0001", reason: str = "wrong date entered",
            method: str = "bank_transfer"):
    from datetime import date
    return a.post(f"{ADMIN_INV}/{invoice}/payment/correct", headers=h, json={
        "corrects_payment_id": corrects, "correction_reason": reason, "paid_on": date.today().isoformat(),
        "method": method, "reference": reference})


def paid_and_voided(a, h, invoice: str, reference: str = "UTR0001") -> str:
    """Pay, then void: the id of the voided payment."""
    r = pay(a, h, invoice, reference)
    assert r.status_code == 201, r.text
    paid = r.json()["payment_id"]
    r = void(a, h, invoice)
    assert r.status_code == 200 and r.json()["payment_id"] == paid, r.text
    return paid


def rows(invoice: str) -> list[tuple]:
    with fixture_db() as conn:
        return conn.execute("SELECT id::text, reference, paid_on, method, amount_minor, corrects_payment_id::text, "
                            "correction_reason, recorded_by::text, recorded_at FROM public.agency_invoice_payments "
                            "WHERE invoice_id = %s ORDER BY recorded_at, id", (invoice,)).fetchall()


def claims(invoice: str) -> list[tuple]:
    with fixture_db() as conn:
        return conn.execute("SELECT reference_key, first_payment_id::text, live_payment_id::text FROM "
                            "public.agency_invoice_payment_references WHERE invoice_id = %s ORDER BY reference_key",
                            (invoice,)).fetchall()


def test_a_correction_is_a_new_linked_record_and_the_old_ones_never_change(enabled, store):  # noqa: F811
    b, _, _, invoice, a, h = approved(enabled, "apc-flow", "XA")
    voided = paid_and_voided(a, h, invoice)
    before = rows(invoice)
    with fixture_db() as conn:
        void_row = conn.execute("SELECT * FROM public.agency_invoice_payment_voids WHERE payment_id = %s",
                                (voided,)).fetchone()
    assert correct(a, h, invoice, voided, reason="").status_code == 422  # a reason is required
    r = correct(a, h, invoice, voided, reason="paid on the 14th, not the 15th")
    assert r.status_code == 201 and r.json()["state"] == "paid", r.text
    new = r.json()["payment_id"]
    assert r.json()["corrects_payment_id"] == voided and new != voided
    after = rows(invoice)
    assert after[0] == before[0] and len(after) == 2  # the original stays exactly as recorded
    assert (after[1][0], after[1][1], after[1][5], after[1][6]) == (new, "UTR0001", voided,
                                                                    "paid on the 14th, not the 15th")
    with fixture_db() as conn:
        assert conn.execute("SELECT * FROM public.agency_invoice_payment_voids WHERE payment_id = %s",
                            (voided,)).fetchone() == void_row  # nor does its void
        assert conn.execute("SELECT action FROM public.agency_invoice_events WHERE invoice_id = %s ORDER BY "
                            "created_at, id", (invoice,)).fetchall()[-3:] == [("paid",), ("payment_voided",),
                                                                              ("payment_corrected",)]
        for sql in ("UPDATE public.agency_invoice_payments SET note = 'x'", "DELETE FROM public.agency_invoice_payments"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):  # append-only, the owner too
                conn.execute(sql)
    assert balance(b)["paid_minor"] == 3000
    assert claims(invoice) == [("UTR0001", voided, new)]  # bound to the invoice, live on the replacement
    assert correct(a, h, invoice, voided).json()["code"] == "invalid_state"  # it is paid again: nothing to correct


def test_repeated_corrections_chain_and_each_voided_record_has_one_replacement(enabled, store):  # noqa: F811
    _, _, _, invoice, a, h = approved(enabled, "apc-chain", "XB")
    first = paid_and_voided(a, h, invoice)
    second = correct(a, h, invoice, first).json()["payment_id"]
    assert void(a, h, invoice, "second entry also wrong").json()["payment_id"] == second
    assert correct(a, h, invoice, first).json()["code"] == "already_corrected"  # one replacement per voided record
    third = correct(a, h, invoice, second, reference="utr0001", reason="third time right")  # any case
    assert third.status_code == 201, third.text
    assert third.json()["corrects_payment_id"] == second
    ids = [r[0] for r in rows(invoice)]
    assert ids[0] == first and ids[1] == second and ids[2] == third.json()["payment_id"]
    assert rows(invoice)[2][1] == "utr0001"  # stored as typed
    assert claims(invoice) == [("UTR0001", first, ids[2])]  # still one claim, live on the latest
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.agency_invoice_payment_voids WHERE payment_id = ANY(%s::uuid[])",
                            (ids[:2],)).fetchone()[0] == 2


@pytest.mark.parametrize("case", ["live_target", "unknown", "other_invoice", "other_reference", "no_reference_swap"])
def test_a_correction_that_does_not_fit_is_refused(enabled, store, case):  # noqa: F811
    _, _, _, invoice, a, h = approved(enabled, f"apc-no-{case[:6]}", "XC" if case != "other_invoice" else "XD")
    if case == "live_target":
        live = pay(a, h, invoice).json()["payment_id"]
        r = correct(a, h, invoice, live)
        assert (r.status_code, r.json()["code"]) == (409, "invalid_state")  # the invoice is paid: nothing to replace
        return
    voided = paid_and_voided(a, h, invoice)
    if case == "unknown":
        r = correct(a, h, invoice, "00000000-0000-4000-8000-000000000000")
        assert (r.status_code, r.json()["code"]) == (404, "correction_target_invalid")
    elif case == "other_invoice":  # a voided payment of ANOTHER invoice is never the target
        _, _, _, other, _, _ = approved(enabled, "apc-no-other2", "XE")
        r = correct(a, h, other, voided)
        assert (r.status_code, r.json()["code"]) == (404, "correction_target_invalid")
    elif case == "other_reference":
        r = correct(a, h, invoice, voided, reference="UTR-DIFFERENT")
        assert (r.status_code, r.json()["code"]) == (409, "correction_reference_mismatch")
        assert pay(a, h, invoice, "UTR-DIFFERENT").status_code == 201  # a fresh reference is a plain record
    else:  # a correction reuses the reference only: another method with the same reference is the same bank transfer
        r = correct(a, h, invoice, voided, method="wire")
        assert r.status_code == 201, r.text
    if case != "no_reference_swap":
        assert len(rows(invoice)) == (2 if case == "other_reference" else 1)


def test_a_reference_ever_recorded_is_refused_on_another_invoice_even_voided(enabled, store):  # noqa: F811
    _, _, _, first, a, h = approved(enabled, "apc-dup1", "XF")
    _, _, _, second, _, _ = approved(enabled, "apc-dup2", "XG")
    live = pay(a, h, first, "UTR-DUP").json()["payment_id"]
    for ref, method in (("UTR-DUP", "bank_transfer"), ("utr-dup", "bank_transfer"), ("Utr-Dup", "wire")):
        assert pay(a, h, second, ref, method=method).json()["code"] == "reference_in_use"  # live: any case, any method
    assert correct(a, h, second, live, "UTR-DUP").json()["code"] in {"correction_target_invalid", "invalid_state"}
    assert void(a, h, first).json()["payment_id"] == live
    for ref, method in (("UTR-DUP", "bank_transfer"), ("utr-dup", "wire")):  # voided: still bound to the first invoice
        r = pay(a, h, second, ref, method=method)
        assert (r.status_code, r.json()["code"]) == (409, "reference_other_invoice")
    assert pay(a, h, first, "UTR-DUP").json()["code"] == "reference_voided"  # its own invoice: through a correction only
    assert correct(a, h, first, live, "utr-dup").status_code == 201
    assert pay(a, h, second, "UTR-DUP").json()["code"] == "reference_in_use"  # live again, on the first invoice
    assert claims(second) == []  # nothing recorded on the other invoice, ever


def test_two_corrections_at_once_create_one_live_record(enabled, store):  # noqa: F811
    """Both requests pass every check against the same state; the reference lock makes the second wait, then see the
    first's record, instead of creating a second live payment."""
    _, _, _, invoice, a, h = approved(enabled, "apc-race", "XH")
    voided = paid_and_voided(a, h, invoice)
    actor = admin_id("apc-race-root")
    result, done = {}, threading.Event()

    def second_correction():
        with db() as c:
            result["value"] = c.execute(CORRECT_SQL, (invoice, actor, voided, "UTR0001", "second request")).fetchone()
        done.set()
    with db() as conn:
        conn.execute("BEGIN")
        assert conn.execute(CORRECT_SQL, (invoice, actor, voided, "UTR0001", "first request")).fetchone()[0] == "paid"
        worker = threading.Thread(target=second_correction)
        worker.start()
        assert not done.wait(1.5), "the second correction did not wait"
        conn.execute("COMMIT")
    worker.join(10)
    assert result["value"][0] in {"already_corrected", "invalid_state", "reference_in_use"}, result
    live = [r for r in rows(invoice) if r[5] == voided]
    assert len(live) == 1 and claims(invoice) == [("UTR0001", voided, live[0][0])]


def test_the_database_keeps_both_rules_without_the_lock(enabled, store):  # noqa: F811
    """A writer that skips the definers (and so the advisory lock) still cannot record a reference twice, bind it to a
    second invoice, or replace a record that is not voided: the claim table's key and the triggers refuse it."""
    _, _, _, first, a, h = approved(enabled, "apc-raw1", "XI")
    _, _, _, second, _, _ = approved(enabled, "apc-raw2", "XJ")
    live = pay(a, h, first, "UTR-RAW").json()["payment_id"]
    insert = ("INSERT INTO public.agency_invoice_payments (invoice_id, agency_id, currency, amount_minor, paid_on, "
              "method, reference, corrects_payment_id, correction_reason, recorded_by) SELECT i.id, i.agency_id, "
              "i.currency, i.amount_minor, current_date, %s::text, %s::text, %s::uuid, %s::text, %s::uuid "
              "FROM public.agency_invoices i WHERE i.id = %s")
    actor = admin_id("apc-raw1-root")

    def attempt(invoice, ref, corrects=None, reason=None, method="wire"):
        with fixture_db() as conn:
            conn.execute(insert, (method, ref, corrects, reason, actor, invoice))

    with pytest.raises(psycopg.errors.UniqueViolation):  # live twice, same invoice
        attempt(first, "utr-raw")
    with pytest.raises(psycopg.errors.UniqueViolation):  # live twice, another invoice
        attempt(second, "UTR-RAW")
    assert void(a, h, first).status_code == 200
    with pytest.raises(psycopg.errors.CheckViolation):  # voided: bound to the first invoice for good
        attempt(second, "UTR-RAW")
    with pytest.raises(psycopg.errors.CheckViolation):  # a plain record on its own invoice goes through a correction
        attempt(first, "UTR-RAW")
    with pytest.raises(psycopg.errors.CheckViolation):  # a correction names a record of the same invoice
        attempt(second, "UTR-RAW", live, "x")
    with pytest.raises(psycopg.errors.CheckViolation):  # ... with the same reference
        attempt(first, "UTR-OTHER", live, "x")
    attempt(first, "utr-raw", live, "direct correction")  # the allowed shape
    with pytest.raises(psycopg.errors.UniqueViolation):  # at most one replacement per voided record
        attempt(first, "UTR-RAW", live, "again")
    with pytest.raises(psycopg.errors.CheckViolation):  # only a voided record is corrected (the replacement is live)
        attempt(first, "UTR-RAW", rows(first)[1][0], "again")
    assert len(rows(first)) == 2 and claims(second) == []


def test_the_claim_table_equals_what_a_restore_of_the_two_records_would_rebuild(enabled, store):  # noqa: F811
    """The claim table is derived: recomputed from the append-only payments and voids it matches exactly, so a restore
    (which brings all three tables from one backup) and a rebuild agree."""
    _, _, _, one, a, h = approved(enabled, "apc-rb1", "XK")
    _, _, _, two, _, _ = approved(enabled, "apc-rb2", "XL")
    first = paid_and_voided(a, h, one, "UTR-A")
    correct(a, h, one, first, "UTR-A")
    pay(a, h, two, "UTR-B")
    void(a, h, two)
    derived = """
        SELECT upper(p.reference), p.invoice_id::text, (array_agg(p.id::text ORDER BY p.recorded_at, p.id))[1],
               max(p.id::text) FILTER (WHERE v.payment_id IS NULL)
        FROM public.agency_invoice_payments p LEFT JOIN public.agency_invoice_payment_voids v ON v.payment_id = p.id
        WHERE p.invoice_id = ANY(%s::uuid[]) GROUP BY upper(p.reference), p.invoice_id
    """
    with fixture_db() as conn:
        want = sorted(conn.execute(derived, ([one, two],)).fetchall(), key=lambda r: r[0])
        have = sorted(conn.execute("SELECT reference_key, invoice_id::text, first_payment_id::text, "
                                   "live_payment_id::text FROM public.agency_invoice_payment_references WHERE "
                                   "invoice_id = ANY(%s::uuid[])", ([one, two],)).fetchall(), key=lambda r: r[0])
    assert want == have and len(have) == 2


def test_each_state_a_restore_can_leave_keeps_the_reference_with_its_invoice(enabled, store):  # noqa: F811
    """A restore returns an EARLIER state of these tables. In each one the reference is still bound to its invoice (live
    or voided), so it cannot be recorded on another, and the lost steps re-apply in order (docs/backup-recovery.md)."""
    _, _, _, one, a, h = approved(enabled, "apc-rs1", "XM")
    _, _, _, other, _, _ = approved(enabled, "apc-rs2", "XN")
    live = pay(a, h, one, "UTR-RS").json()["payment_id"]  # state 1: restored from before the void
    assert pay(a, h, other, "UTR-RS").json()["code"] == "reference_in_use"
    assert void(a, h, one).json()["payment_id"] == live  # re-applied
    assert pay(a, h, other, "UTR-RS").json()["code"] == "reference_other_invoice"  # state 2: before the correction
    assert correct(a, h, one, live, "UTR-RS", "re-applied after a restore").status_code == 201  # re-applied
    assert pay(a, h, other, "UTR-RS").json()["code"] == "reference_in_use"  # state 3: the final state


def test_an_enforced_passkey_grant_is_bound_to_the_correction(verifier, enabled, store):  # noqa: F811
    """With step-up enforced the definer refuses a correction without a grant, with a plain payment grant for the same
    method and reference, and with a grant bound to a different corrected record; only the exact one authorizes it."""
    _, _, _, invoice, a, h = approved(enabled, "apc-su", "XO")
    voided = paid_and_voided(a, h, invoice)
    target = f"agency-invoice:{invoice}"
    base = {"method": "bank_transfer", "reference": "UTR0001"}
    uid, sid, auth = enrolled(verifier, "apc-su-pass")
    actor = uid  # the administrator who holds the passkey

    def approval(action: str, params: dict) -> tuple:
        g = grant(verifier, uid, sid, auth, {"action": action, "target": target, "params": params})
        return g["grant_id"], uid, sid, g["action"], g["target"], g["params_hash"]

    def attempt(args: tuple | None):
        with db() as conn, conn.transaction():
            if args:
                assert conn.execute(CONSUME, args).fetchone()[0] == "ok"
            return conn.execute(CORRECT_SQL, (invoice, actor, voided, "UTR0001", "approved")).fetchone()[0]
    set_enforcement("active")
    try:
        with pytest.raises(REFUSED):
            attempt(None)
        with pytest.raises(REFUSED):  # a plain payment grant: same method and reference, other action
            attempt(approval("agency.invoice.pay", base))
        with pytest.raises(REFUSED):  # a correction grant for another corrected record
            attempt(approval("agency.invoice.payment.correct", {**base, "corrects": "00000000-0000-4000-8000-000000000001"}))
        with pytest.raises(REFUSED):  # a correction grant without the corrected record
            attempt(approval("agency.invoice.payment.correct", base))
        assert attempt(approval("agency.invoice.payment.correct", {**base, "corrects": voided})) == "paid"
    finally:
        set_enforcement("draft")
    assert len(rows(invoice)) == 2


def test_the_runtime_roles_may_call_the_definers_and_read_but_nothing_else(enabled):  # noqa: F811
    """The writer, the triggers and the claim table are closed to the app role (the readonly role alone reads the
    derived table); the app calls only the three public definers."""
    with db() as conn:
        for sql in ("SELECT * FROM public.agency_invoice_payment_write(gen_random_uuid(), gen_random_uuid(), "
                    "NULL, 'wire', current_date, 'x', NULL, NULL, 'x')",
                    "INSERT INTO public.agency_invoice_payment_references (reference_key, invoice_id, first_payment_id) "
                    "VALUES ('X', gen_random_uuid(), gen_random_uuid())",
                    "UPDATE public.agency_invoice_payment_references SET live_payment_id = NULL",
                    "SELECT public.agency_invoice_payment_reference_claim()"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):  # read-only for the readonly role alone
            conn.execute("SELECT count(*) FROM public.agency_invoice_payment_references")
