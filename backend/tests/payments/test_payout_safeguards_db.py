"""Migration 0123: creator payouts and agency payments are refused by the database until their safeguards are installed.
The list of every way to the guarded tables is at the end: a new function that reaches one fails there."""

import re
from datetime import date

import psycopg
import pytest

from tests.agency.test_agency_commission_rates_db import admin_id
from tests.agency.test_agency_invoicing_db import ADMIN_INV, store  # noqa: F401 (store: the fixture)
from tests.agency.test_agency_payments_db import EVIDENCE, EVIDENCE_SQL
from tests.agency.test_agency_payments_db import _forget_switches, approved, pay, payments_switch, void  # noqa: F401
from tests.agency.test_agency_payout_countries_db import _forget_countries  # noqa: F401 (autouse)
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.agency.test_payee_list_entry_db import listed
from tests.integration import db, fixture_db, requires_db
from tests.payments.safeguard_standin import AGENCY, MARK, PAYOUT, installed, pinned, safeguards_present, standin_sql
from tests.payments.test_ledger_db import ROLES, _paid_in, as_role
from tests.payments.test_ledger_payout_db import drop_alerts  # noqa: F401 (the fixture)
from tests.payments.test_payout_batches_db import _admin_session, _approve, _batch, _creator, _digest, _events, \
    _export, _post_with, api, forget_approvers, gate_open, record_approver  # noqa: F401 (api, gate_open: fixtures)
from tests.payments.test_reversals_b_db import ISSUE, _ago, _issue, _now

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
CLOSED = "HC123"
CREATOR_LIST = ["hold_history", "refund_dispute_reconciliation", "provider_evidence_resolution",
                "provider_format_verified", "funds_control", "receipt_verification"]
AGENCY_LIST = ["payee_verification_bound", "voided_payment_kept", "payment_evidence", "check_before_transfer",
               "refund_dispute_reconciliation"]
SWITCH = ("INSERT INTO public.agency_finance_switches (switch, enabled, evidence, reason) "
          "VALUES ('payments', true, '{\"fixture\": true}', 'test')")
# {table: an insert that stops at the guard, or, with the guard open, at a missing value: it never leaves a row}
EMPTY = {t: f"INSERT INTO public.{t} DEFAULT VALUES" for t in (
    "ledger_payout_manifests", "ledger_payout_exports", "ledger_payout_export_deliveries", "payment_payout_clearances")}
EMPTY["ledger_payout_approval_policy"] = ("INSERT INTO public.ledger_payout_approval_policy (effective_from, reason) "
                                          "VALUES (clock_timestamp(), 'test: a payout approval policy')")
AGENCY_EMPTY = "INSERT INTO public.agency_invoice_payments DEFAULT VALUES"


@pytest.fixture
def approver():
    yield record_approver
    forget_approvers()


def _refused(sql: str, args=()) -> str:
    """The guard's message; the owner's own insert, so no missing right is what refuses."""
    with fixture_db() as conn, pytest.raises(psycopg.Error) as e:
        conn.execute(sql, args)
    assert e.value.sqlstate == CLOSED, e.value
    return str(e.value)


def _count(table: str) -> int:
    with fixture_db() as conn:
        return conn.execute(f"SELECT count(*) FROM public.{table}").fetchone()[0]


# ── the lists ──

def test_both_lists_are_complete_and_no_runtime_role_reads_or_changes_them():
    # without a verification, as other tests leave some that no passkey approved; the first entry then has its safeguard
    # (0133). When it is back: tests/agency/test_payee_list_entry_db.py. The second has its own too (0138):
    # tests/agency/test_agency_payment_safeguards_db.py
    assert listed([]) == AGENCY_LIST[2:]
    with fixture_db() as conn:
        assert conn.execute(f"SELECT public.{PAYOUT}()").fetchone() == (CREATOR_LIST,)
        for fn in (PAYOUT, AGENCY, "payout_safeguard_guard", "agency_payment_safeguard_guard"):
            assert conn.execute("SELECT pg_get_userbyid(proowner) FROM pg_proc WHERE proname = %s",
                                (fn,)).fetchall() == [("hyperchat_owner",)]
            for role in ROLES:
                assert not conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                                        (role, f"public.{fn}()")).fetchone()[0], (role, fn)
    with db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(standin_sql(PAYOUT))
    with db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("ALTER TABLE public.ledger_payout_exports DISABLE TRIGGER ledger_payout_exports_safeguard")


@pytest.mark.parametrize("table", sorted(EMPTY))
def test_the_owners_own_insert_is_refused_and_names_what_is_missing(table):
    before = _count(table)
    message = _refused(EMPTY[table])
    assert table in message and all(entry in message for entry in CREATOR_LIST)
    assert _count(table) == before


@pytest.mark.parametrize("answer", [*(f"ARRAY['{e}']::text[]" for e in CREATOR_LIST), "NULL::text[]"])
def test_each_entry_alone_and_an_unknown_answer_keep_every_table_closed(answer):
    with safeguards_present(PAYOUT, answer):
        for table, sql in EMPTY.items():
            assert table in _refused(sql)


@pytest.mark.parametrize("answer", [*(f"ARRAY['{e}']::text[]" for e in AGENCY_LIST), "NULL::text[]"])
def test_each_agency_entry_alone_and_an_unknown_answer_keep_agency_payments_closed(answer):
    with safeguards_present(AGENCY, answer):
        for sql in (SWITCH, AGENCY_EMPTY):
            _refused(sql)


def test_an_empty_list_opens_its_own_tables_and_not_the_other_side():
    with safeguards_present(PAYOUT):
        for sql in EMPTY.values():
            with fixture_db() as conn, pytest.raises(psycopg.errors.NotNullViolation):
                conn.execute(sql)
        _refused(SWITCH)
        _refused(AGENCY_EMPTY)
    with safeguards_present(AGENCY):
        # 9144's payment guard answers before NOT NULL: a row with neither a clearance nor its own exception is no payment
        with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege,
                                                 match="clearance or its own exception"):
            conn.execute(AGENCY_EMPTY)
        for sql in EMPTY.values():
            _refused(sql)
    assert installed(PAYOUT) == pinned(PAYOUT) and installed(AGENCY) == pinned(AGENCY)


# ── creator payouts, through the routes and the clearance ──

def _unspent(action: str, batch: int) -> bool:
    with fixture_db() as conn:
        return conn.execute("SELECT consumed_at IS NULL FROM public.stepup_grants WHERE action = %s AND target = %s "
                            "ORDER BY created_at DESC LIMIT 1", (action, f"payout-batch:{batch}")).fetchone()[0]


def _closed(r) -> bool:
    return r.status_code == 409 and r.json()["code"] == "safeguards_missing" and "NOT EXECUTED" not in r.text


def test_no_file_leaves_with_an_approver_recorded_before_the_lock(api, approver):  # noqa: F811
    """Manifest, first export and the same file again: refused, no row, no file, the passkey approval not used up."""
    sid, _ = _creator()
    batch = _batch(sid)
    a, ha, auth, owner = _admin_session(api, "payg-a")
    with safeguards_present(PAYOUT):
        approver(owner)
    assert _approve(a, ha, auth, batch, _digest(batch)).status_code == 200  # an approval lets nothing out
    r = _post_with(a, ha, auth, "payout.manifest.export", batch, {}, "manifest", None)
    assert _closed(r), r.text
    assert _unspent("payout.manifest.export", batch) and _events(batch) == 1
    with safeguards_present(PAYOUT):
        assert _post_with(a, ha, auth, "payout.manifest.export", batch, {}, "manifest", None).status_code == 200
    exports, deliveries = _count("ledger_payout_exports"), _count("ledger_payout_export_deliveries")
    r = _export(a, ha, auth, batch)
    assert _closed(r), r.text
    assert _unspent("payout.batch.export", batch) and _events(batch) == 2
    assert (_count("ledger_payout_exports"), _count("ledger_payout_export_deliveries")) == (exports, deliveries)
    with safeguards_present(PAYOUT):
        assert _export(a, ha, auth, batch).status_code == 200
    r = _export(a, ha, auth, batch)
    assert _closed(r), r.text
    assert _unspent("payout.batch.export", batch)
    assert (_count("ledger_payout_exports"), _count("ledger_payout_export_deliveries")) == (exports + 1, deliveries + 1)


@pytest.mark.parametrize("currency, amount", [("INR", "100"), ("USD", "10")])
def test_a_clearance_is_refused_for_a_rupee_and_a_foreign_donation(currency, amount):
    sid, _ = _creator()
    did, _ = _paid_in(sid, amount, "890.74" if currency == "USD" else amount, currency)
    before = _count("payment_payout_clearances")
    with as_role("hyperchat_ledger") as conn, pytest.raises(psycopg.Error) as e:
        conn.execute(ISSUE, (_ago(1), _now(), "1 hour"))
    assert e.value.sqlstate == CLOSED and _count("payment_payout_clearances") == before
    assert did in _issue()[4]  # the same call with the safeguards in place lists the donation


# ── agency payments ──

def test_the_agency_payment_switch_can_be_turned_off_but_not_on():
    assert "agency_finance_switches" in _refused(SWITCH)
    payments_switch(False)
    with fixture_db() as conn:
        for enabled in (True, False):  # the other switch is not a payment
            conn.execute("INSERT INTO public.agency_finance_switches (switch, enabled, evidence, reason) "
                         "VALUES ('eligibility', %s, '{\"fixture\": true}', 'test')", (enabled,))
        assert not conn.execute("SELECT public.agency_finance_switch_on('payments')").fetchone()[0]


def test_a_switch_that_was_already_on_lets_no_payment_or_correction_be_recorded(portal, store):  # noqa: F811
    before = portal.app_state.settings
    portal.app_state.settings = before.model_copy(update={"agency_payments_enabled": True})
    try:
        with safeguards_present(AGENCY):
            payments_switch(True)
            _, _, _, invoice, a, h = approved(portal, "apsg-pay", "XA")
            assert pay(a, h, invoice, "UTR-SG-1").status_code == 201
            voided = void(a, h, invoice).json()["payment_id"]
            _, _, _, other, _, _ = approved(portal, "apsg-new", "XB")
        assert _closed(pay(a, h, other, "UTR-SG-2"))  # the routes: the same answer as a payout route
        assert _closed(a.post(f"{ADMIN_INV}/{invoice}/payment/correct", headers=h, json={
            "corrects_payment_id": voided, "correction_reason": "wrong date", "paid_on": date.today().isoformat(),
            "method": "bank_transfer", "reference": "UTR-SG-1", **EVIDENCE}))
    finally:
        portal.app_state.settings = before
    actor, rows = admin_id("apsg-pay-root"), _count("agency_invoice_payments")
    for sql, args in (
            ("SELECT * FROM public.agency_invoice_payment_record(%s, %s, current_date, 'bank_transfer', 'UTR-SG-2', "
             f"NULL, NULL, {EVIDENCE_SQL})", (other, actor)),
            ("SELECT * FROM public.agency_invoice_payment_correct(%s, %s, %s, current_date, 'bank_transfer', "
             f"'UTR-SG-1', 'wrong date', NULL, NULL, {EVIDENCE_SQL})", (invoice, actor, voided))):
        with db() as conn, pytest.raises(psycopg.Error) as e:
            conn.execute(sql, args)
        assert e.value.sqlstate == CLOSED, e.value
    assert _count("agency_invoice_payments") == rows
    with fixture_db() as conn:
        assert conn.execute("SELECT DISTINCT state FROM public.agency_invoices WHERE id IN (%s, %s)",
                            (invoice, other)).fetchall() == [("approved",)]


# ── every way to a guarded table ──

GUARDED = {"ledger_payout_approval_policy": PAYOUT, "ledger_payout_manifests": PAYOUT, "ledger_payout_exports": PAYOUT,
           "ledger_payout_export_deliveries": PAYOUT, "payment_payout_clearances": PAYOUT,
           "agency_finance_switches": AGENCY, "agency_invoice_payments": AGENCY}
WRITERS = {"ledger_payout_approval_policy": set(),  # the database owner's own insert only
           "ledger_payout_manifests": {"ledger_payout_manifest_build"},
           "ledger_payout_exports": {"ledger_payout_export_batch"},
           "ledger_payout_export_deliveries": {"ledger_payout_export_batch"},
           "payment_payout_clearances": {"payment_payout_clearance_issue"},
           "agency_finance_switches": set(),  # likewise
           "agency_invoice_payments": {"agency_invoice_payment_write"}}
READERS = {"ledger_payout_approval_policy": {
               "ledger_payout_batch_approve", "ledger_payout_batch_problem", "ledger_payout_batch_reject",
               "ledger_payout_config_guard", "ledger_payout_export_batch", "ledger_payout_manifest_build",
               "ledger_payout_walk_prepare",
               # 0124: the recorded approver is also the account that records settlement evidence
               "ledger_settlement_owner_grant", "ledger_settlement_owner_guard", "ledger_settlement_transfer_check",
               # 9144: and the one who clears an agency transfer; a change of that account ends the clearance
               "agency_invoice_clear", "agency_clearance_end", "agency_transfer_guard"},
           "ledger_payout_manifests": {"ledger_payout_export_batch"},
           "payment_payout_clearances": {"payment_payout_clearance_check"},
           "agency_finance_switches": {"agency_finance_switch_on", "agency_payment_safeguard_guard"},
           "agency_invoice_payments": {"agency_invoice_payment_correction_guard", "agency_invoice_payment_void",
                                       "agency_invoices_guard",
                                       # 0138: an invoice with a payment record is never invalidated, nor offered for
                                       # payment; the list looks for the triggers that keep those records
                                       "agency_invoice_decide", "agency_invoices_payable", AGENCY,
                                       # 9144: whether a transfer is already a payment
                                       "agency_invoice_clear", "agency_transfer_exception_resolve",
                                       "agency_transfer_exceptions_list", "agency_transfer_problems",
                                       "agency_transfer_report", "agency_transfers_pending",
                                       # 9144: the last look, reads only: payment_recorded
                                       "agency_invoice_clearance_check"}}
# {function that inserts, or calls one that does: the runtime roles that may execute it}
REACH = {"ledger_payout_manifest_build": {"hyperchat_app"}, "ledger_payout_export_batch": {"hyperchat_app"},
         "payment_payout_clearance_issue": {"hyperchat_ledger"}, "agency_invoice_payment_write": set(),
         "agency_invoice_payment_record": {"hyperchat_app"}, "agency_invoice_payment_correct": {"hyperchat_app"}}
# both run "SELECT EXISTS (SELECT 1 FROM <their own table>)" only
RUN_TIME_SQL = {"payment_accounting_append_only", "payment_evidence_guard"}
DYNAMIC = re.compile(r"\bexecute\s+(?!function\b|procedure\b)", re.I)  # SQL a function puts together cannot be searched


def _functions(conn) -> dict[str, str]:
    """{name: definition without comments} of every function outside the system schemas."""
    rows = conn.execute(
        "SELECT p.proname || CASE WHEN n.nspname = 'public' THEN '' ELSE '@' || n.nspname END, "
        "string_agg(pg_get_functiondef(p.oid), E'\\n') FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%' AND "
        "p.prokind IN ('f', 'p') AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass "
        "AND d.objid = p.oid AND d.deptype = 'e') GROUP BY 1").fetchall()
    return {name: re.sub(r"/\*.*?\*/", " ", re.sub(r"--[^\n]*", " ", text), flags=re.S) for name, text in rows}


def _writes(text: str, table: str) -> bool:
    return bool(re.search(rf'(insert\s+into|merge\s+into|copy)\s+(only\s+)?("?public"?\s*\.\s*)?"?{table}\b',
                          text, re.I))


def _differences(functions: dict[str, str]) -> list[str]:
    """Every difference between these functions and the lists above, of all tables together ([] = exactly the lists)."""
    out, reach = [], set()

    def compare(what: str, found: set, listed: set) -> None:
        out.extend([f"{what}: {n} is not listed" for n in sorted(found - listed)]
                   + [f"{what}: {n} is listed but not found" for n in sorted(listed - found)])
    for table in GUARDED:
        writers = {n for n, t in functions.items() if _writes(t, table)}
        reach |= writers
        compare(f"writes {table}", writers, WRITERS[table])
        compare(f"reads {table}", {n for n, t in functions.items() if re.search(rf"\b{table}\b", t)} - writers,
                READERS.get(table, set()))
    while more := {n for n, t in functions.items() if any(re.search(rf"\b{r}\b", t) for r in reach)} - reach:
        reach |= more
    compare("leads to a writer", reach, set(REACH))
    compare("SQL put together at run time", {n for n, t in functions.items() if DYNAMIC.search(t)}, RUN_TIME_SQL)
    return out


def test_every_function_that_reaches_a_guarded_table_is_known():
    """A new function that names, writes or leads to a guarded table fails here until it is listed; so does a function
    that puts SQL together at run time, and a listed one that is gone. All differences are shown at once."""
    with fixture_db() as conn:
        functions = _functions(conn)
        assert len(functions) > 300
        differences = _differences(functions)
        assert not differences, "\n".join(differences)
        for fn, expected in REACH.items():
            allowed = {r for (r,) in conn.execute(
                "SELECT r.rolname FROM pg_roles r, pg_proc p WHERE p.proname = %s AND r.rolname LIKE 'hyperchat\\_%%' "
                "AND r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator') AND NOT r.rolsuper "
                "AND has_function_privilege(r.oid, p.oid, 'EXECUTE')", (fn,))}
            assert allowed == expected, fn


def test_the_search_notices_new_functions_in_the_database():
    """A new writer, a caller of it, a reader and one that puts SQL together, each created for real and rolled back."""
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        conn.execute("CREATE FUNCTION public.zz_writer() RETURNS void LANGUAGE sql AS $$ "
                     "INSERT  INTO ledger_payout_exports (body) VALUES ('x') $$")
        conn.execute("CREATE FUNCTION public.zz_caller() RETURNS void LANGUAGE plpgsql AS $$ "
                     "BEGIN PERFORM public.zz_writer(); END $$")
        conn.execute("CREATE FUNCTION public.zz_reader() RETURNS bigint LANGUAGE sql AS $$ "
                     "SELECT count(*) FROM public.agency_invoice_payments $$")
        conn.execute("CREATE FUNCTION public.zz_run_time() RETURNS void LANGUAGE plpgsql AS $$ "
                     "BEGIN EXECUTE format('SELECT %s', 1); END $$")
        text = conn.execute("SELECT pg_get_functiondef('public.zz_writer()'::regprocedure)").fetchone()[0]
        assert _differences(_functions(conn)) == [
            "writes ledger_payout_exports: zz_writer is not listed",
            "reads agency_invoice_payments: zz_reader is not listed",
            "leads to a writer: zz_caller is not listed", "leads to a writer: zz_writer is not listed",
            "SQL put together at run time: zz_run_time is not listed"]
    assert _writes(text, "ledger_payout_exports") and not _writes(text, "ledger_payout_export_deliveries")
    assert DYNAMIC.search("BEGIN EXECUTE format('x'); END") and not DYNAMIC.search("EXECUTE FUNCTION public.x()")


def _assert_each_change_is_reported(functions: dict[str, str]) -> None:
    for table in GUARDED:  # on every table, not only the first
        assert not WRITERS[table] & READERS.get(table, set()), table
        assert _differences({**functions, "zz_new": f"SELECT 1 FROM public.{table}"}) == [
            f"reads {table}: zz_new is not listed"]
        assert _differences({**functions, "zz_new": f"INSERT INTO public.{table} DEFAULT VALUES"}) == [
            f"writes {table}: zz_new is not listed", "leads to a writer: zz_new is not listed"]
        for kind, names in (("writes", WRITERS[table]), ("reads", READERS.get(table, set()))):
            for name in names:
                gone = {n: t for n, t in functions.items() if n != name}
                assert f"{kind} {table}: {name} is listed but not found" in _differences(gone), name


def test_the_search_notices_a_new_and_a_missing_function_on_every_table():
    with fixture_db() as conn:
        functions = _functions(conn)
    assert _differences(functions) == []
    _assert_each_change_is_reported(functions)


def test_every_guarded_table_has_its_guard_and_no_other_way_in():
    """The guard is on and before every row; nobody but the owner may insert; no rule or view rewrites into the table."""
    with fixture_db() as conn:
        found = {r[0]: r[1:] for r in conn.execute(
            "SELECT c.relname, p.proname, t.tgenabled::text, t.tgtype::int, t.tgqual IS NULL FROM pg_trigger t JOIN "
            "pg_class c ON c.oid = t.tgrelid JOIN pg_proc p ON p.oid = t.tgfoid WHERE p.proname LIKE '%\\_safeguard\\_guard'")}
        assert found == {t: ("payout_safeguard_guard" if side == PAYOUT else "agency_payment_safeguard_guard", "O", 7, True)
                         for t, side in GUARDED.items()}  # 7 = ROW, BEFORE, INSERT
        for table in GUARDED:
            assert conn.execute(
                "SELECT count(*) FROM pg_class c, aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) a WHERE "
                "c.oid = %s::regclass AND a.privilege_type IN ('INSERT', 'TRIGGER') AND a.grantee <> c.relowner",
                (f"public.{table}",)).fetchone() == (0,), table
            assert conn.execute("SELECT count(*) FROM pg_rewrite w JOIN pg_depend d ON d.classid = "
                                "'pg_rewrite'::regclass AND d.objid = w.oid WHERE d.refobjid = %s::regclass",
                                (f"public.{table}",)).fetchone() == (0,), table
        assert conn.execute("SELECT count(*) FROM pg_proc WHERE prosrc LIKE %s", (f"%{MARK}%",)).fetchone() == (0,)
