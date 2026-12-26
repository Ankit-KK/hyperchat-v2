"""0122 on PostgreSQL, Q-115: "If settlement evidence is missing, incomplete or inconsistent, the affected donation
remains unsettled." Each case gives one Razorpay donation of 100 USD evidence that must not count, or takes its evidence
away again (SEC1's A3-1 to A3-5, and a settlement total that is not the sum of its lines).

The settlements are written by the settlement sync's own function; the bank receipts are the owner's."""

import json
import re
import secrets
from datetime import datetime, timedelta

import pytest

from app.core.timezones import IST
from tests.integration import db, fixture_db, requires_db
from tests.payments.receipt_standin import test_only_receipts_count_as_verified  # noqa: F401 (the fixture)
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_db import _post, _refund
from tests.payments.test_ledger_fx_settlement_db import _alerts, _clean_fx, _limit, _record, _rzp_usd  # noqa: F401
from tests.payments.test_ledger_fx_shares_db import (GATED, SWITCH, _blocks, _clean_shares, _final, _marker, _net,  # noqa: F401
                                                     _payable, _refund_rows, _refunded, _shares)
from tests.payments.test_ledger_settlement_db import (_clean, _inr_donation, _line, _matches, _preview,  # noqa: F401
                                                      _receipt_call, _ref, _synced, importer)
from tests.payments.test_ledger_stripe_db import _rate, _spost, _stripe_paid
from tests.payments.test_payout_batches_db import gate_open  # noqa: F401 (autouse fixture)
from tests.stepup.test_mfa_api import admin_browser, api  # noqa: F401 (api: the fixture)
from tests.stepup.test_stepup_db import verifier  # noqa: F401 (importer's fixture)

# the receipts of these tests count as verified (TEST-ONLY); without that: test_ledger_fx_receipt_verified_db
pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active", "test_only_receipts_count_as_verified")]
WHEN = "2026-12-20T10:00:00+00:00"  # fixed: a line read twice has the same facts
INR = 891500


def _row(ref: str, pid: str, gross: int = INR, **kw) -> dict:
    return _line(pid, pid, gross, settlement=ref, fee=2000, tax=360, **{"when": WHEN, "on_hold": False, **kw})


def _donation() -> tuple[str, str, str, str]:
    sid = _creator()
    return sid, *_rzp_usd(sid), _ref("setl_TEST")


def _settled() -> tuple[str, str, str, str]:
    """A donation that is final on good evidence."""
    sid, did, pid, ref = _donation()
    _synced([_row(ref, pid)])
    assert _final(did) == "final" and _payable(sid)[0] == _shares(INR)["creator"] and _blocks(sid) == []
    return sid, did, pid, ref


def _walk(n: int = 1000) -> dict:
    with fixture_db() as conn:
        conn.execute(SWITCH, (True, 500))
    with db("hyperchat_ledger_poster") as conn:
        return conn.execute(GATED, (n,)).fetchone()[0]


def _unsettled(sid: str, did: str, before: dict, answer: str = "awaiting_evidence") -> None:
    """Nothing is recorded, nothing moves, nothing is payable. A record would be permanent (0098)."""
    assert _final(did) == answer
    assert _record(did) is None and _marker(did) is None and _net(did) == before and _payable(sid)[0] == 0


def _withdrawn(sid: str, did: str) -> None:
    """The account is held at once, nothing is undone, and the walker says so once a day."""
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", "settlement evidence withdrawn")]
    marker, net = _marker(did), _net(did)
    _walk(), _walk()
    assert _alerts(did) == ["evidence_withdrawn"] and _final(did) == "evidence_withdrawn"
    assert (_marker(did), _net(did)) == (marker, net) and marker is not None


# ── missing or incomplete ───────────────────────────────────────────────────────

@pytest.mark.parametrize("status, hold", [("failed", False), ("created", False), (None, False), ("processed", None)],
                         ids=["failed", "not_sent", "no_status", "unknown_hold"])
def test_a_settlement_that_is_not_sent_or_whose_hold_is_unknown_does_not_count(status, hold):
    sid, did, pid, ref = _donation()
    before = _net(did)
    assert _synced([_row(ref, pid, on_hold=hold)], status=status)["result"] == "applied"
    _unsettled(sid, did, before)
    assert _matches(pid)[-1][0] == "pending"


@pytest.mark.parametrize("change", ["failed", "on_hold", "unknown_hold"])
def test_evidence_withdrawn_after_the_final_rate_holds_the_account_and_is_reported(change):
    sid, did, pid, ref = _settled()
    hold = {"failed": False, "on_hold": True, "unknown_hold": None}[change]
    _synced([_row(ref, pid, on_hold=hold)], status="failed" if change == "failed" else "processed", receipt=False)
    assert _matches(pid)[-1][0] == "pending"
    _withdrawn(sid, did)


@pytest.mark.parametrize("arrived", [None, INR - 2361, INR])
def test_the_bank_receipt_of_the_whole_settlement_comes_first(arrived):
    """None: no receipt. The two others are not the settlement's net (one paisa short; the gross)."""
    sid, did, pid, ref = _donation()
    before = _net(did)
    _synced([_row(ref, pid)], receipt=False)
    wrong = arrived and _receipt_call(settlement_ref=ref, reference=_ref("BANK"), amount=arrived)["receipt_id"]
    _unsettled(sid, did, before)
    good = _receipt_call(settlement_ref=ref, reference=_ref("BANK"), amount=INR - 2360, supersedes=wrong)["receipt_id"]
    assert _final(did) == "final"
    _receipt_call(settlement_ref=ref, reference=_ref("BANK"), amount=0, supersedes=good)  # the owner withdraws it
    _withdrawn(sid, did)


def test_an_imported_file_alone_settles_nothing_and_the_preview_says_so(importer):  # noqa: F811
    sid, did, pid, ref = _donation()
    before = _net(did)
    rows = [_row(ref, pid)]
    assert _preview(importer.uid, rows)["classes"] == {"pending": 1}
    assert importer(rows)[0]["classes"] == {"pending": 1}
    importer.receipt(settlement_ref=ref, reference=_ref("BANK"), amount=INR - 2360)
    _unsettled(sid, did, before)
    _synced(rows, receipt=False)  # the provider confirms the same line and says the settlement was sent
    assert _matches(pid)[-1][0] == "fx_difference" and _final(did) == "final"
    assert _preview(importer.uid, rows)["classes"] == importer(rows)[0]["classes"] == {"fx_difference": 1}


def test_a_file_line_the_provider_never_reported_stops_its_settlement_from_counting(importer):  # noqa: F811
    sid, did, pid, ref = _settled()
    rows = [_row(ref, "pay_TESTledg" + secrets.token_hex(5), 100000), _row(ref, pid)]
    assert _preview(importer.uid, rows)["classes"] == {"unmatched": 1, "pending": 1}
    assert importer(rows)[0]["classes"] == {"unmatched": 1, "pending": 1}
    _withdrawn(sid, did)
    # the provider now reports that line too; a read that changes nothing is not stored, so it stays unconfirmed
    assert _synced(rows, receipt=False)["result"] == "already_applied"
    assert _blocks(sid)[0][3] == "settlement evidence withdrawn"


# ── inconsistent ────────────────────────────────────────────────────────────────

def test_a_settlement_whose_total_is_not_the_sum_of_its_lines_does_not_count():
    sid, did, pid, ref = _donation()
    before = _net(did)
    assert _synced([_row(ref, pid)], reported=500000)["discrepancies_new"] == 1
    _unsettled(sid, did, before)
    # the rest of the lines arrive and the provider's total is their sum
    rest = _row(ref, "pay_TESTledg" + secrets.token_hex(5), 102360)
    _synced([_row(ref, pid), rest], receipt=False)
    _receipt_call(settlement_ref=ref, reference=_ref("BANK"), amount=100000)
    assert _final(did) == "final"


def test_a_total_that_stops_agreeing_after_the_final_rate_withdraws_the_evidence():
    """The lines did not change; the rule reads the report itself. Once reported it stays: the
    provider's agreement is stored nowhere, so the same total never clears it (closed, never open)."""
    sid, did, pid, ref = _settled()
    out = _synced([_row(ref, pid)], reported=500000, receipt=False)
    assert (out["result"], out["discrepancies_new"]) == ("already_applied", 1)
    _withdrawn(sid, did)
    assert _synced([_row(ref, pid)], receipt=False)["discrepancies_new"] == 0
    assert _blocks(sid)[0][3] == "settlement evidence withdrawn"


def test_a_line_the_provider_now_reports_differently_withdraws_its_settlement():
    sid, did, pid, ref = _settled()
    assert _synced([_row(ref, pid, INR + 100)], receipt=False)["result"] == "conflict"
    _withdrawn(sid, did)


@pytest.mark.parametrize("change, kw, result", [({"gross": INR + 100}, {}, "conflict"), ({}, {"reported": 1}, "already_applied"),
                                                ({"available_on": WHEN}, {"reported": 1}, "applied")],
                         ids=["conflict", "already_applied", "applied"])
def test_every_sync_that_contradicts_the_evidence_alerts_the_donation_at_once(change, kw, result):
    """The final-shares switch is off and no walker has run."""
    sid, did, pid, ref = _settled()
    assert _alerts(did) == []
    assert _synced([_row(ref, pid, **change)], receipt=False, **kw)["result"] == result
    assert _alerts(did) == ["evidence_withdrawn"]
    _withdrawn(sid, did)


def test_a_donation_posted_after_its_two_settlements_is_alerted_when_they_are_read_again():
    sid = _creator()
    did, pid = _rzp_usd(sid, post=False)
    twice = [[_row(_ref("setl_TEST"), pid)] for _ in range(2)]
    for rows in twice:
        _synced(rows, receipt=False)
    assert _post(did) == "recognized" and _alerts(did) == []
    assert [_synced(rows, receipt=False)["result"] for rows in twice] == ["already_applied"] * 2
    assert _alerts(did) == ["refused_duplicate_evidence"]
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", "settlement evidence duplicate")]


def test_a_report_refused_for_its_form_changes_no_evidence():
    """So it needs no alert of the donation: none of its codes is one that stops a settlement from counting."""
    sid, did, _, ref = _settled()
    with fixture_db() as conn:
        run, = conn.execute("INSERT INTO public.ledger_settlement_sync_runs (run_id, provider, event, trigger, "
                            "interval_hours, fetch_from) VALUES (gen_random_uuid(), 'razorpay', 'started', 'schedule', 1, "
                            "now()) RETURNING run_id").fetchone()
        for code in ("no_lines", "unknown_type", "bad_row", "missing_column", "empty", "too_many_rows",
                     "duplicate_column", "bad_encoding", "too_large", "payout_not_automatic"):
            assert conn.execute("SELECT public.ledger_settlement_sync_report(%s, %s, %s)", (run, ref, code)
                                ).fetchone()[0] == {"result": "refused", "code": code}
    assert _blocks(sid) == [] and _final(did) == "already_final" and _alerts(did) == []


# ── the limit ───────────────────────────────────────────────────────────────────

def test_without_a_recorded_limit_nothing_becomes_final():
    sid, did, pid, ref = _donation()
    before = _net(did)
    _synced([_row(ref, pid)])
    _limit(None)
    _unsettled(sid, did, before, "awaiting_limit")
    _limit(500)
    assert _final(did) == "final"


def test_a_hundredfold_amount_is_refused_reported_and_never_recorded():
    sid, did, pid, ref = _donation()
    before = _net(did)
    _synced([_row(ref, pid, INR * 100)])
    for _ in range(2):
        _unsettled(sid, did, before, "refused_rate_limit")
    assert _alerts(did) == ["refused_rate_limit"]
    _synced([_row(ref, pid, INR * 100)], status="failed", receipt=False)  # failed, and the bank credited it
    _synced([_row(_ref("setl_TEST"), pid)])  # another one, with its own receipt: the first receipt is unexplained
    assert _blocks(sid) == [("creator", did, "fx_unreconciled", "settlement evidence unresolved")]
    assert _alerts(did) == ["refused_rate_limit", *["refused_unresolved_evidence"] * 2]  # the settlement, then its receipt
    _unsettled(sid, did, before, "refused_unresolved_evidence")
    with fixture_db() as conn:
        own, = conn.execute("SELECT id FROM public.ledger_settlement_receipts WHERE settlement_ref = %s", (ref,)).fetchone()
    _receipt_call(settlement_ref=_ref("setl_TEST"), reference=_ref("BANK"), amount=INR * 100 - 2360, supersedes=own)
    assert _blocks(sid) == []
    assert _final(did) == "final" and _payable(sid)[0] == _shares(INR)["creator"]


@pytest.mark.parametrize("gross, answer", [(935277, "final"), (935278, "refused_rate_limit"),
                                           (846203, "final"), (846202, "refused_rate_limit")])
def test_the_limit_is_five_percent_of_the_recorded_rate_both_ways(gross, answer):
    _, did, pid, ref = _donation()  # 890740 +/- 44537
    _synced([_row(ref, pid, gross)])
    assert _final(did) == answer


def test_a_record_from_before_the_limit_does_not_pass_it():
    sid, did, pid, ref = _donation()
    _synced([_row(ref, pid)])
    with fixture_db() as conn:
        assert conn.execute("SELECT public.ledger_fx_settle(%s)", (did,)).fetchone()[0] == "settled"
    _limit(1)  # 0.01 %: the recorded difference is 0.085 %
    assert _final(did) == "refused_rate_limit" and _marker(did) is None and _payable(sid)[0] == 0
    assert _alerts(did) == ["refused_rate_limit"]


def test_refused_donations_never_hold_back_the_ones_behind_them():
    cases = {"rate": {"gross": INR * 100}, "total": {"reported": 1}, "receipt": {"receipt": False}}
    refused = {}
    for name, kw in cases.items():
        _, did, pid, ref = _donation()
        _synced([_row(ref, pid, kw.pop("gross", INR))], **kw)
        refused[name] = did
    _, good, pid, ref = _donation()
    _synced([_row(ref, pid)])
    _walk(1)
    assert _marker(good) is not None and all(_record(d) is None for d in refused.values())
    assert _alerts(refused["rate"]) == ["refused_rate_limit"]


# ── refunds ─────────────────────────────────────────────────────────────────────

def _refund_settlement(ref: str, refund: str, pid: str, cost: int, **kw) -> dict:
    """The refund inside a settlement that still pays out: a payment of somebody else covers it."""
    other = _row(ref, "pay_TESTledg" + ref[-8:], 5000000)
    return _synced([_line(refund, pid, -cost, kind="refund", settlement=ref, on_hold=False, when=WHEN), other], **kw)


def _refund_of_half() -> tuple[str, str, str]:
    _, did, pid, _ = _settled()
    refs: list = []
    _refund(did, pid, 5000, refs, "USD")
    assert _post(did) == "reversed"
    return did, pid, refs[0][0]


@pytest.mark.parametrize("kw", [{"status": "failed"}, {"reported": 1}, {"receipt": False}],
                         ids=["failed", "total", "no_receipt"])
def test_what_a_refund_cost_needs_the_same_evidence(kw):
    did, pid, refund = _refund_of_half()
    _refund_settlement(_ref("setl_TEST"), refund, pid, 445000, **kw)
    assert _refunded(did) == "missing_evidence" and _refund_rows(did) == ([], [])


def test_a_refund_cost_outside_the_limit_is_refused_and_reported():
    did, pid, refund = _refund_of_half()
    _refund_settlement(_ref("setl_TEST"), refund, pid, 4450000)
    assert _refunded(did) == _refunded(did) == "refused_rate_limit"
    assert _refund_rows(did) == ([], []) and _alerts(did) == ["refused_rate_limit"]


def test_a_refund_cost_whose_evidence_is_withdrawn_is_reported():
    did, pid, refund = _refund_of_half()
    ref = _ref("setl_TEST")
    _refund_settlement(ref, refund, pid, 445000)
    assert _refunded(did) == "refund_recorded"
    rows = _refund_rows(did)
    _refund_settlement(ref, refund, pid, 445000, status="failed", receipt=False)
    _walk(), _walk()
    assert _refund_rows(did) == rows and _alerts(did) == ["refused_refund_evidence"]


# ── Stripe: the same rule for its status names ──────────────────────────────────

@pytest.mark.parametrize("hold", [None, False])
def test_an_unknown_hold_stops_a_razorpay_line_and_never_a_stripe_one(hold):
    """Stripe has no hold and its parser stores it as unknown: there `available` decides alone (0124 relies on it)."""
    def ready(provider: str, settled, status) -> bool:
        with fixture_db() as conn:
            return conn.execute("SELECT public.ledger_settlement_ready(%s, %s, %s, %s)",
                                (provider, settled, hold, status)).fetchone()[0]
    assert ready("stripe", None, "available") is True
    assert ready("stripe", None, "pending") is ready("stripe", None, None) is ready("stripe", True, None) is False
    assert ready("razorpay", True, None) is (hold is False)
    assert ready("razorpay", None, None) is ready("razorpay", False, None) is False


@pytest.mark.parametrize("hold", [None, False])  # None: as the Stripe parser stores it
@pytest.mark.parametrize("status", ["paid", "failed", "canceled", "pending", "in_transit"])
def test_a_stripe_line_counts_only_in_a_paid_payout(status, hold):
    did = _stripe_paid(_creator(), "100", "INR")
    assert _spost(did) == "recognized"
    with fixture_db() as conn:
        pi = conn.execute("SELECT provider_payment_id FROM public.ledger_entries WHERE donation_id = %s LIMIT 1",
                          (did,)).fetchone()[0]
    line = _ref("txn_TEST")
    _synced([_line(line, pi, 10000, settlement=_ref("po_TEST"), utr=None, settled=None, on_hold=hold, status="available",
                   when=WHEN)], provider="stripe", status=status)
    with fixture_db() as conn:
        assert conn.execute("SELECT t.on_hold, t.provider_status FROM public.ledger_settlement_line_states t "
                            "JOIN public.ledger_settlement_lines l ON l.id = t.line_id WHERE l.line_ref = %s",
                            (line,)).fetchall() == [(hold, "available")]
    assert _matches(line)[-1][0] == ("exact" if status == "paid" else "pending")
    assert _final(did) == "awaiting_settlement_record" and _marker(did) is None  # rule 8 (P-14): even a paid payout


# ── a rupee donation through Razorpay is not affected, and the donor's amount never moves ───────────────────────────
# Owner 2026-12-23: "Preserve the original donation amount shown to creators and all existing Razorpay INR behaviour."

@pytest.mark.parametrize("gross, classed", [(10000, "exact"), (9000, "unexplained")])
@pytest.mark.parametrize("evidence", ["file", "file_unknown_hold", "failed", "no_status", "total_mismatch", "no_receipt"])
def test_a_rupee_donation_through_razorpay_is_classed_and_paid_as_before_0122(importer, evidence, gross, classed):  # noqa: F811
    """The evidence that leaves a foreign donation unsettled, with no limit recorded either: 0094's classes, the same
    booked shares, payable from the start, no hold, and nothing for the final-rate functions to do."""
    _limit(None)
    sid = _creator()
    did, pid = _inr_donation(sid)
    before = _net(did)
    assert before == _shares(10000) and _payable(sid) == (before["creator"], 0)
    ref = _ref("setl_TEST")
    rows = [_line(pid, pid, gross, settlement=ref, when=WHEN, on_hold=None if evidence == "file_unknown_hold" else False)]
    if evidence.startswith("file"):
        assert _preview(importer.uid, rows)["classes"] == {classed: 1}
        assert importer(rows)[0]["classes"] == {classed: 1}
    else:
        _synced(rows, status={"failed": "failed", "no_status": None}.get(evidence, "processed"),
                reported=gross + 1 if evidence == "total_mismatch" else None, receipt=False)
    assert [m[0] for m in _matches(pid)] == [classed]
    assert _final(did) == "out_of_scope" and _record(did) is None and _marker(did) is None
    assert _net(did) == before and _payable(sid) == (before["creator"], 0) and _blocks(sid) == []
    refs: list = []
    _refund(did, pid, 4000, refs)
    assert _post(did) == "reversed" and _net(did) == _shares(6000)
    assert _payable(sid) == (_shares(6000)["creator"], 0) and _blocks(sid) == []


def test_a_rupee_line_the_provider_holds_or_has_not_settled_is_still_pending(importer):  # noqa: F811
    _, pid = _inr_donation(_creator())
    for state in ({"on_hold": True}, {"settled": False}, {"settled": None}):
        ref = _ref("pay_")
        rows = [_line(ref, pid, 10000, settlement=_ref("setl_TEST"), utr=_ref("UTRTEST"), **state)]
        assert _preview(importer.uid, rows)["classes"] == importer(rows)[0]["classes"] == {"pending": 1}


def test_one_file_with_a_rupee_and_a_foreign_donation_classes_each_by_its_own_rule(importer):  # noqa: F811
    sid, did, usd, ref = _donation()
    _, inr = _inr_donation(sid)
    rows = [_row(ref, usd), _line(inr, inr, 10000, settlement=ref, when=WHEN)]
    assert _preview(importer.uid, rows)["classes"] == importer(rows)[0]["classes"] == {"pending": 1, "exact": 1}
    assert _final(did) == "awaiting_evidence"


def test_the_creator_sees_the_same_original_amount_before_and_after_the_final_rate(api):  # noqa: F811
    """The donation list, the totals and the CSV file through the real API: the same text, except the time the totals were
    read (`as_of`)."""
    sid, did, pid, ref = _donation()
    b, _ = admin_browser(api, "fx-original-amount")
    base, today = f"/api/v1/dashboard/streamers/{sid}/donations", datetime.now(IST).date()

    def seen() -> list[str]:
        out = [b.get(base), b.get(f"{base}/stats"),
               b.get(f"{base}/export.csv", params={"from": today - timedelta(days=1), "to": today})]
        assert [r.status_code for r in out] == [200] * 3, [r.text for r in out]
        text = [r.text for r in out]
        text[1], stamps = re.subn(r'"as_of":"[^"]+"', '"as_of":""', text[1])
        assert stamps == 1
        return text

    before, shares = seen(), _net(did)
    (item,) = json.loads(before[0])["donations"]
    assert (item["amount"], item["currency"], item["amount_inr"]) == (100, "USD", 8907.4)
    _synced([_row(ref, pid)])
    assert _final(did) == "final" and _net(did) == _shares(INR) != shares  # the booked shares did move
    assert seen() == before
