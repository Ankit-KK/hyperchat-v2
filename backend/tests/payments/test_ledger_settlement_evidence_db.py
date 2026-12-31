"""Migration 0155 on PostgreSQL: whether the provider reported each settlement fee and tax, the admin read of a
settlement's lines (fees, tax, provider and HyperChat holds, totals per currency), and discrepancy currencies.

Owner conditions (2026-12-20, Option A) these tests hold: an explicit zero, a missing value and a historical value are
told apart; Stripe tax is never 0; a missing value is never 0 in a response or a total; a repeated import never erases
evidence; nothing historical is rewritten. Every row is TEST-ONLY (synthetic fake providers and owner fixtures),
removed after each test."""

import copy

import pytest
import psycopg
from psycopg.types.json import Jsonb

from tests.integration import db, fixture_db, requires_db
from tests.payments.settlement_sync_fakes import FakeProvider, load
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_creator_fee_read_db import _not_signed_in_administrators, _signed_in_admin
from tests.payments.test_ledger_settlement_db import _inr_donation, _line, _ref, _when, importer  # noqa: F401
from tests.payments.test_reversals_b_db import _monitor_ran, _resolve_mismatches
from tests.payments.test_settlement_sync_db import _age_runs, _clean, _rows, _small_pages, _switched_on, _sync  # noqa: F401
from tests.stepup import session_read_check
from tests.stepup.test_stepup_db import verifier  # noqa: F401 (the fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
READ = "SELECT o_result, o_data FROM public.ledger_admin_settlement_lines(%s, %s, %s, %s, %s)"
LIST = ("SELECT o_code, o_reported_minor, o_computed_minor, o_reported_currency, o_computed_currency, o_amount_kind, "
        "o_currency_status FROM public.ledger_settlement_discrepancies_list(%s) WHERE o_code = %s")


def _read(provider: str, ref: str, limit: int = 200, offset: int = 0, actor=None):
    with db() as conn:
        return conn.execute(READ, (actor or _signed_in_admin(), provider, ref, limit, offset)).fetchone()


def _lines(provider: str, ref: str) -> dict:
    result, data = _read(provider, ref)
    assert result == "ok", result
    return {line["line_ref"]: line for line in data["lines"]}


def _flags(ref: str) -> tuple:
    return tuple(_rows("SELECT fee_reported, tax_reported FROM public.ledger_settlement_lines WHERE line_ref = %s",
                       (ref,))[0])


def _all_lines(provider: str, refs: tuple) -> dict:
    return {k: v for ref in refs for k, v in _lines(provider, ref).items()}


def _txn(data: dict, txn_id: str) -> dict:
    return next(t for k, pages in data.items() if k.startswith("balance_transactions:")
                for page in pages for t in page["data"] if t["id"] == txn_id)


# ── evidence written by both writers ─────────────────────────────────────────────────────────────────────────────────

def test_the_sync_records_razorpay_fee_and_tax_as_reported_and_stripe_tax_as_never_reported():
    assert _sync("razorpay", FakeProvider("razorpay")) == "succeeded"
    assert _sync("stripe", FakeProvider("stripe")) == "succeeded"
    flags = _rows("SELECT b.provider, l.fee_reported, l.tax_reported, count(*) FROM public.ledger_settlement_lines l "
                  "JOIN public.ledger_settlement_batches b ON b.id = l.batch_id GROUP BY 1, 2, 3 ORDER BY 1")
    assert flags == [("razorpay", True, True, 5), ("stripe", True, False, 5)]
    lines = _all_lines("stripe", ("po_TEST000000001", "po_TEST000000002"))
    assert all(line["tax"] == {"status": "not_reported_by_provider", "minor": None, "unverified_stored_minor": None}
               for line in lines.values())
    assert lines["txn_TESTRE0000001"]["fee"]["status"] == "reported" and lines["txn_TESTRE0000001"]["fee"]["minor"] == 0
    rzp = _lines("razorpay", "setl_TEST0000000001")["pay_TESTPAY0000001"]
    assert (rzp["fee"]["minor"], rzp["fee"]["status"], rzp["tax"]["minor"], rzp["tax"]["status"]) == (
        2000, "reported", 360, "reported")


def test_a_file_import_stores_an_explicit_zero_as_reported_and_a_blank_as_not_reported(importer):  # noqa: F811
    zero, blank = _ref("pay_"), _ref("pay_")
    result, _ = importer([_line(zero, _ref("pay_"), 10000),
                          _line(blank, _ref("pay_"), 10000, fee_reported=False, tax_reported=False)])
    assert result["result"] == "imported", result
    assert (_flags(zero), _flags(blank)) == ((True, True), (False, False))
    lines = _lines("razorpay", "setl_TEST1")
    assert lines[zero]["fee"] == {"status": "reported", "minor": 0, "unverified_stored_minor": None}
    assert lines[blank]["fee"] == {"status": "not_reported_by_provider", "minor": None, "unverified_stored_minor": None}


@pytest.mark.parametrize("change", [
    {"fee_reported": None}, {"tax_reported": "true"}, {"fee_reported": 1},
    {"fee_reported": False, "fee_minor": 5, "net_minor": 9995}])  # not reported, yet a value
def test_a_malformed_or_missing_flag_is_refused_never_read_as_reported(change):
    row = {**_line("pay_TESTMALF1", None, 10000), **change}
    without = {k: v for k, v in _line("pay_TESTMALF2", None, 10000).items() if k not in ("fee_reported", "tax_reported")}
    with fixture_db() as conn:
        assert conn.execute("SELECT public.ledger_settlement_row_ok(%s)", (Jsonb(row),)).fetchone()[0] is False
        assert conn.execute("SELECT public.ledger_settlement_row_ok(%s)", (Jsonb(without),)).fetchone()[0] is False


def test_the_table_refuses_an_unreported_value_that_is_not_zero_whoever_writes(importer):  # noqa: F811
    ref = _ref("pay_")
    importer([_line(ref, _ref("pay_"), 10000, fee=200, tax=36)])
    with pytest.raises(psycopg.errors.CheckViolation), fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.ledger_settlement_lines DISABLE TRIGGER ledger_settlement_lines_append_only")
        conn.execute("UPDATE public.ledger_settlement_lines SET fee_reported = false WHERE line_ref = %s", (ref,))


# ── a repeated import never erases evidence (lines are immutable: the first write stands) ────────────────────────────

def test_a_later_report_that_omits_a_reported_zero_fee_keeps_it_reported():
    assert _sync("stripe", FakeProvider("stripe")) == "succeeded"
    data = copy.deepcopy(load("stripe"))
    _txn(data, "txn_TESTRE0000001")["fee"] = None  # the same line, now without its fee
    _age_runs(7)
    assert _sync("stripe", FakeProvider("stripe", data)) == "succeeded"
    assert _flags("txn_TESTRE0000001") == (True, False)
    assert _rows("SELECT count(*) FROM public.ledger_settlement_discrepancies WHERE code = 'line_conflict'") == [(0,)]


def test_a_later_report_that_omits_a_reported_non_zero_fee_is_a_refused_conflict_and_keeps_the_stored_value():
    assert _sync("stripe", FakeProvider("stripe")) == "succeeded"
    data = copy.deepcopy(load("stripe"))
    txn = _txn(data, "txn_TESTCH0000002")
    txn["fee"], txn["net"] = None, txn["amount"]
    _age_runs(7)
    assert _sync("stripe", FakeProvider("stripe", data)) == "succeeded"
    assert _rows("SELECT fee_minor, fee_reported FROM public.ledger_settlement_lines WHERE line_ref = 'txn_TESTCH0000002'"
                 ) == [(117, True)]
    assert _rows("SELECT code FROM public.ledger_settlement_discrepancies WHERE code = 'line_conflict'") == [
        ("line_conflict",)]


def test_a_later_explicit_zero_does_not_upgrade_a_line_stored_as_not_reported(importer):  # noqa: F811
    """The first write stands both ways: a value the provider did not report stays not reported."""
    ref = _ref("pay_")
    pid = _ref("pay_")
    when = _when()  # the same line twice
    importer([_line(ref, pid, 10000, when=when, fee_reported=False, tax_reported=False)])
    again, _ = importer([_line(ref, pid, 10000, when=when)])
    assert again["result"] == "imported" and again["lines_new"] == 0 and _flags(ref) == (False, False)


def test_a_historical_line_stays_unverified_after_a_new_report_and_is_never_given_as_zero():
    assert _sync("stripe", FakeProvider("stripe")) == "succeeded"
    with fixture_db() as conn, conn.transaction():  # as 0094/0099 stored it: no flags
        conn.execute("ALTER TABLE public.ledger_settlement_lines DISABLE TRIGGER ledger_settlement_lines_append_only")
        conn.execute("UPDATE public.ledger_settlement_lines SET fee_reported = NULL, tax_reported = NULL")
        conn.execute("ALTER TABLE public.ledger_settlement_lines ENABLE TRIGGER ledger_settlement_lines_append_only")
    _age_runs(7)
    assert _sync("stripe", FakeProvider("stripe")) == "succeeded"
    assert _rows("SELECT DISTINCT fee_reported, tax_reported FROM public.ledger_settlement_lines") == [(None, None)]
    result, data = _read("stripe", "po_TEST000000002")
    line = {x["line_ref"]: x for x in data["lines"]}["txn_TESTCH0000002"]
    assert line["fee"] == {"status": "unverified_historical", "minor": None, "unverified_stored_minor": 117}
    assert line["tax"]["status"] == "not_reported_by_provider" and line["tax"]["minor"] is None  # Stripe: never 0
    totals = data["totals_by_currency"][line["currency"]]
    assert totals["fee"]["total_minor"] is None and totals["fee"]["unverified_historical"] == totals["lines"]


# ── totals: only when every value is reported ────────────────────────────────────────────────────────────────────────

def test_a_total_is_given_only_when_every_line_reported_the_value(importer):  # noqa: F811
    a, b = _ref("pay_"), _ref("pay_")
    importer([_line(a, _ref("pay_"), 10000, fee=200, tax=36, settlement="setl_TOTALS1"),
              _line(b, _ref("pay_"), 10000, fee=100, tax=18, settlement="setl_TOTALS1")])
    totals = _read("razorpay", "setl_TOTALS1")[1]["totals_by_currency"]["INR"]
    assert (totals["fee"]["total_minor"], totals["tax"]["total_minor"], totals["lines"]) == (300, 54, 2)
    c = _ref("pay_")
    importer([_line(c, _ref("pay_"), 10000, tax=18, settlement="setl_TOTALS1", fee_reported=False)])
    totals = _read("razorpay", "setl_TOTALS1")[1]["totals_by_currency"]["INR"]
    assert totals["fee"] == {"total_minor": None, "reported": 2, "not_reported_by_provider": 1,
                             "unverified_historical": 0}
    assert totals["tax"]["total_minor"] == 72


# ── holds, labelled by source; nothing is released ───────────────────────────────────────────────────────────────────

def test_provider_and_hyperchat_holds_are_labelled_and_a_missing_reason_is_said(importer):  # noqa: F811
    _resolve_mismatches()  # an open payout gate, whatever another suite left
    _monitor_ran()
    sid = _creator()
    _, pid = _inr_donation(sid)
    held, free, silent = _ref("pay_"), _ref("pay_"), _ref("pay_")
    importer([_line(held, pid, 10000, on_hold=True), _line(free, _ref("pay_"), 10000, on_hold=False),
              _line(silent, _ref("pay_"), 10000, on_hold=None)])
    lines = _lines("razorpay", "setl_TEST1")
    assert {k: lines[k]["provider_hold"]["status"] for k in (held, free, silent)} == {
        held: "on_hold", free: "not_on_hold", silent: "not_reported_by_provider"}
    assert all(x["provider_hold"]["source"] == "provider" and x["provider_hold"]["reason"] is None
               and x["provider_hold"]["reason_status"] == "not_reported_by_provider" for x in lines.values())
    assert lines[free]["hyperchat_hold"] == {"source": "hyperchat", "status": "no_linked_donation", "reasons": None}
    linked = lines[held]["hyperchat_hold"]
    assert linked["source"] == "hyperchat" and isinstance(linked["reasons"], list) and linked["donation_id"]
    # approved, no agency; the other cases: test_ledger_settlement_holds_db.py
    assert (linked["status"], linked["reasons"]) == ("not_held", [])
    gate = _read("razorpay", "setl_TEST1")[1]["payout_gate"]
    assert gate["source"] == "hyperchat" and isinstance(gate["ok"], bool)


def test_a_newer_state_that_omits_the_hold_does_not_erase_it(importer):  # noqa: F811
    ref, pid = _ref("pay_"), _ref("pay_")
    when = _when()  # the same line twice
    importer([_line(ref, pid, 10000, when=when, settled=False, on_hold=True)])
    importer([_line(ref, pid, 10000, when=when, settled=True, on_hold=None)])
    assert _lines("razorpay", "setl_TEST1")[ref]["provider_hold"]["status"] == "on_hold"


def test_the_read_is_for_a_signed_in_admin_only_and_refuses_bad_input():
    assert _read("razorpay", "setl_NONE")[0] == "not_found"
    with db("hyperchat_app") as conn:  # a direct call, past the route's own checks
        for why, actor in _not_signed_in_administrators().items():
            assert conn.execute(READ, (actor, "razorpay", "setl_NONE", 200, 0)).fetchone() == ("not_authorized", None), why
    for provider, ref, limit, offset in (("paypal", "setl_1", 10, 0), ("razorpay", "setl-1", 10, 0),
                                         ("razorpay", "setl_1", 0, 0), ("razorpay", "setl_1", 201, 0),
                                         ("razorpay", "setl_1", 10, -1)):
        assert _read(provider, ref, limit, offset)[0] == "bad_request"


# ── discrepancy currencies ───────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("case", session_read_check.CASES)
def test_the_read_checks_the_session_as_it_is_now(case):
    def read(conn, who):
        result = conn.execute(READ, (who, "razorpay", "setl_NONE", 200, 0)).fetchone()[0]
        return "ok" if result == "not_found" else result  # served: it looked
    session_read_check.CASES[case](read)


def test_a_discrepancy_amount_carries_its_currency_and_a_count_never_does():
    assert _sync("razorpay", FakeProvider("razorpay")) == "succeeded"
    assert _sync("stripe", FakeProvider("stripe")) == "succeeded"
    with db() as conn:
        total = conn.execute(LIST, ("razorpay", "total_mismatch")).fetchall()
        unmatched = conn.execute(LIST, (None, "unmatched")).fetchall()
    assert total == [("total_mismatch", 29000, 29292, "INR", "INR", "money", "recorded")]
    assert unmatched  # no donation here: an unmatched line has no amounts, so no currency is applicable
    assert all(r[5:] == (("none", "not_applicable") if r[1] is None and r[2] is None else ("money", "recorded"))
               and (r[3] == "INR") == (r[1] is not None) and (r[4] == "INR") == (r[2] is not None) for r in unmatched)
    data = copy.deepcopy(load("stripe"))
    txn = _txn(data, "txn_TESTCH0000002")
    txn["fee"], txn["net"] = 118, txn["net"] - 1
    _age_runs(7)
    assert _sync("stripe", FakeProvider("stripe", data)) == "succeeded"
    with db() as conn:
        conflict = conn.execute(LIST, ("stripe", "line_conflict")).fetchall()
    assert [r[3:] for r in conflict] == [(None, None, "count", "not_applicable")] and conflict[0][2] == 1


def test_a_discrepancy_stored_before_0155_says_its_currency_is_unknown():
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.ledger_settlement_discrepancies (provider, settlement_ref, code, reported_minor, "
                     "computed_minor) VALUES ('razorpay', 'setl_TESTOLD01', 'total_mismatch', 10, 11)")
    with db() as conn:
        assert conn.execute(LIST, ("razorpay", "total_mismatch")).fetchall() == [
            ("total_mismatch", 10, 11, None, None, "money", "unknown")]
    with pytest.raises(Exception), fixture_db() as conn:  # a count never gets a currency
        conn.execute("INSERT INTO public.ledger_settlement_discrepancies (provider, settlement_ref, code, "
                     "computed_minor, computed_currency) VALUES ('razorpay', 'setl_TESTOLD02', 'line_conflict', 1, 'INR')")


def test_the_sync_records_inr_for_an_unexplained_discrepancy_with_amounts():
    """An INR line matched to a posted donation but disagreeing with it: the only line discrepancy that carries amounts
    (0094: an unmatched one never does). Both are INR paise, so both currencies are INR and the list says recorded."""
    _, pid = _inr_donation(_creator())  # 100.00 INR posted: 10000 paise expected
    data = copy.deepcopy(load("razorpay"))
    row = next(r for k, pages in data.items() if k.startswith("recon:")
               for page in pages for r in page["items"] if r["entity_id"] == "pay_TESTPAY0000001")
    row.update({"entity_id": pid, "amount": 9000, "credit": 9000, "fee": 0, "tax": 0})  # settled 9000: disagrees
    assert _sync("razorpay", FakeProvider("razorpay", data)) == "succeeded"
    assert _rows("SELECT code, reported_minor, computed_minor, reported_currency, computed_currency "
                 "FROM public.ledger_settlement_discrepancies WHERE line_ref = %s", (pid,)) == [
        ("unexplained", 9000, 10000, "INR", "INR")]
    with db() as conn:
        assert [r for r in conn.execute(LIST, ("razorpay", "unexplained")).fetchall()] == [
            ("unexplained", 9000, 10000, "INR", "INR", "money", "recorded")]
