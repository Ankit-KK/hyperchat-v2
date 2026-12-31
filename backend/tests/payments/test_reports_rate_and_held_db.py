"""Migration 0151 on PostgreSQL: the final rate (0122) and the held money of rejected donations (0123) in the reports.

The figures come from the real writers. A test that reads the whole ledger dates its own donation into 2001 first, so its
report holds no row of another test and must reconcile completely. Synthetic rows only."""

import secrets
from datetime import UTC, datetime, timedelta

import pytest

from tests.agency.test_agency_commission_accrual_db import accrue, seed_rate
from tests.agency.test_agency_commission_rates_db import affiliation
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.integration import fixture_db, mark_creators, requires_db
from tests.payments.receipt_standin import test_only_receipts_count_as_verified  # noqa: F401 (the fixture)
from tests.payments.test_ledger_fx_settlement_db import (PROVISIONAL, _clean_fx, _record, _rzp_usd,  # noqa: F401
                                                         _settle, _settled_line)
from tests.payments.test_ledger_db import _post, _refund
from tests.payments.test_ledger_fx_shares_db import (_clean_shares, _final, _final_entries, _marker,  # noqa: F401
                                                     _refund_line, _refunded)
from tests.payments.test_ledger_held_funds_db import (SWITCH, _booked, _clean_held, _creator, _moderate,  # noqa: F401
                                                      _one, _sync, started)
from tests.payments.test_ledger_payout_db import _admin
from tests.payments.test_ledger_settlement_db import _clean, importer  # noqa: F401 (fixtures)
from tests.payments.test_ledger_stripe_db import _spost, _stripe_paid
from tests.payments.test_payout_batches_db import gate_open  # noqa: F401 (autouse fixture)
from tests.payments.test_reports_db import (ALL, LONG_AGO, NONE, TEST, _grown, _lines, _now, assert_adds_up, clean_reports,  # noqa: F401
                                            date_back)
from tests.stepup.test_stepup_db import verifier  # noqa: F401 (importer's fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active", "test_only_receipts_count_as_verified")]
JAN, FEB = datetime(2001, 1, 1, tzinfo=UTC), datetime(2001, 2, 1, tzinfo=UTC)
RATE, HELD, WAITS = "fx_adjustments_final", "held_funds_rejected_donations", "rejected_not_in_held_account"
RECORDS = "records_not_yet_settled_at_period_end"


def _built(conn, start=JAN, end=FEB) -> dict:
    return conn.execute("SELECT public.report_build_platform(%s, %s)", (start, end)).fetchone()[0]


def _january() -> tuple[dict, list]:
    with fixture_db() as conn:
        report = _built(conn)
    assert report["reconciliation"]["ok"] is True, report["reconciliation"]
    return assert_adds_up(report["lines"]), report["lines"]


def _until_now() -> tuple[dict, list]:
    with fixture_db() as conn:
        lines = _lines(conn, None, LONG_AGO, _now(conn))
    return assert_adds_up(lines), lines


def _base() -> dict:
    _one(_creator()[0])  # an empty ledger prints no ledger line at all
    return _until_now()[0]


def _amounts(found: dict, section: str, key: str) -> dict:
    return {whose: found[section, whose, key, "INR"][1] for whose in (ALL, TEST, NONE)}


def _rewrite(conn, table: str, sql: str, *params) -> None:
    """TEST-ONLY: change an append-only row, as the owner."""
    conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
    assert conn.execute(f"UPDATE public.{table} SET {sql}", params).rowcount == 1
    conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")


def _check(report: dict, name: str) -> bool:
    assert report["reconciliation"]["ok"] is all(c["ok"] for c in report["reconciliation"]["checks"])
    return {c["name"]: c["ok"] for c in report["reconciliation"]["checks"]}[name]


# ── held money ───────────────────────────────────────────────────────────────────

def test_held_money_leaves_the_shares_keeps_the_report_reconciled_and_stands_apart(started):  # noqa: F811
    sid, _ = _creator()
    mark_creators([sid], "test")
    did, _ = _one(sid)
    _moderate(did, "rejected")
    assert _sync(did) == "moved_to_held" and _booked(did) == {"held": 10000}
    date_back(did, JAN + timedelta(days=9))
    with fixture_db() as conn:  # the identity without `held`, as it was before 0123: no report could be stored
        assert conn.execute("SELECT sum(amount_minor) FILTER (WHERE component = 'gross'), sum(amount_minor) FILTER "
                            "(WHERE component IN ('creator', 'tds', 'platform')) FROM public.ledger_entries "
                            "WHERE donation_id = %s", (did,)).fetchone() == (10000, 0)
    found, lines = _january()
    for key in ("moved_in_period", "held_at_period_end"):
        assert _amounts(found, HELD, key) == {ALL: 10000, TEST: 10000, NONE: 0}
    assert found["ledger", TEST, "razorpay/held_move/creator/closing", "INR"] == [-8900, -8900]
    assert _amounts(found, WAITS, "still_in_the_shares")[TEST] == 0
    assert {x["status"] for x in lines if x["section"].startswith(HELD)} == {"held"}

    with fixture_db() as conn, conn.transaction(force_rollback=True):  # another amount than its record says: not stored
        _rewrite(conn, "ledger_held_moves", "held_inr_paise = held_inr_paise + 1 WHERE donation_id = %s", did)
        assert _check(_built(conn), "held_money_equals_its_records") is False

    with fixture_db() as conn, conn.transaction(force_rollback=True):  # the record alone, its entries gone
        _rewrite(conn, "ledger_held_moves", "moved_at = %s WHERE donation_id = %s", JAN + timedelta(days=9), did)
        conn.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER ledger_entries_append_only")
        conn.execute("DELETE FROM public.ledger_entries WHERE donation_id = %s AND entry_kind = 'held_move'", (did,))
        assert _check(_built(conn), "held_money_equals_its_records") is False

    _moderate(did, "approved")
    assert _sync(did) == "moved_back"
    date_back(did, JAN + timedelta(days=9))
    assert _amounts(_january()[0], HELD, "held_at_period_end") == {ALL: 0, TEST: 0, NONE: 0}


def test_a_refund_of_held_money_stands_as_a_negative_rest_until_the_next_move(started):  # noqa: F811
    sid, _ = _creator()
    mark_creators([sid], "test")
    did, pid = _one(sid)
    _moderate(did, "rejected")
    assert _sync(did) == "moved_to_held"
    _refund(did, pid, 2500, [])
    assert _post(did) == "reversed"
    for held, rest, then in ((10000, -2500, "adjusted"), (7500, 0, "unchanged")):  # together always what is left
        date_back(did, JAN + timedelta(days=9))
        found, lines = _january()
        assert _amounts(found, HELD, "held_at_period_end")[TEST] == held
        assert _amounts(found, WAITS, "still_in_the_shares")[TEST] == rest
        assert _sync(did) == then
    assert all("negative while a refund" in x["note"] for x in lines if x["section"].startswith(WAITS))


def test_before_the_switch_is_on_nothing_is_called_zero_and_rejected_money_is_named():
    sid, _ = _creator()
    before = _base()
    did, _ = _one(sid)
    _moderate(did, "rejected")
    assert _sync(did) == "before_start" and _booked(did) == {"creator": 8900, "platform": 1100}
    after, lines = _until_now()
    for section in (RATE, HELD):  # no amount, and why
        (line,) = [x for x in lines if x["section"].partition("/")[0] == section]
        assert (line["status"], line["amount_minor"], line["amount_inr_paise"]) == ("unavailable", None, None)
        assert line["note"].startswith("not available yet")
    for n, grown in ((1, 10000), (2, 1), (3, 0)):  # the money, the donations, those already exported for payment
        assert _grown(before, after, WAITS, "still_in_the_shares", n=n) == ({ALL: grown, NONE: grown} if grown else {})
    with fixture_db() as conn:
        conn.execute(SWITCH, (True,))
    found, _ = _until_now()
    assert _amounts(found, HELD, "held_at_period_end") == {ALL: 0, TEST: 0, NONE: 0}  # started: now 0 is a figure


# ── the final rate ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("gross", [PROVISIONAL, 891500, 889900])
def test_a_donation_is_settled_by_its_final_shares_not_by_the_recorded_rate_alone(importer, gross):  # noqa: F811
    sid, _ = _creator()
    mark_creators([sid], "test")
    base = _base()
    did, pid = _rzp_usd(sid)
    _settled_line(importer, pid, gross)
    _settle(did)
    assert _record(did) is not None  # 0098's record: the rule before 0122 stopped counting it here
    waiting, _ = _until_now()
    assert _grown(base, waiting, "fx_provisional", RECORDS, "", 2) == {ALL: 1, TEST: 1}
    assert _final(did) == "final"
    settled, lines = _until_now()
    assert _grown(base, settled, "fx_provisional", RECORDS, "", 2) == {}
    changed = {"final_settlement_adjustment"} if gross != PROVISIONAL else set()  # no difference, no entry
    for kind, statuses in (("gross_recognized", {"provisional"}), ("fx_settlement_adjustment", changed),
                           ("fx_final_share", changed)):
        assert {x["status"] for x in lines if x["key"].startswith(f"razorpay/{kind}/") and x["currency"] == "USD"} == statuses

    date_back(did, JAN + timedelta(days=9))
    with fixture_db() as conn:
        _rewrite(conn, "ledger_fx_share_settlements", "settled_at = %s WHERE donation_id = %s", JAN + timedelta(days=9), did)
    found, _ = _january()
    for key in ("gross_changed_by_the_final_rate_in_period", "gross_changed_by_the_final_rate_cumulative"):
        assert _amounts(found, RATE, key) == {ALL: gross - PROVISIONAL, TEST: gross - PROVISIONAL, NONE: 0}
    if gross != PROVISIONAL:
        with fixture_db() as conn, conn.transaction(force_rollback=True):
            _rewrite(conn, "ledger_fx_share_settlements", "creator_change_paise = creator_change_paise - 1, "
                     "platform_change_paise = platform_change_paise + 1 WHERE donation_id = %s", did)  # a wrong split only
            assert _check(_built(conn), "final_rate_changes_equal_their_records") is False
        assert {x["note"].split(" - ")[0] for x in lines if "/fx_settlement_adjustment/" in x["key"]} == {"memo"}
        with fixture_db() as conn, conn.transaction(force_rollback=True):  # the record alone, its entries gone
            conn.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER ledger_entries_append_only")
            conn.execute("DELETE FROM public.ledger_entries WHERE donation_id = %s AND entry_kind = 'fx_final_share'", (did,))
            assert _check(_built(conn), "final_rate_changes_equal_their_records") is False


def test_a_refund_after_the_final_rate_prints_what_it_cost_beyond_the_booked_amount(importer):  # noqa: F811
    sid, _ = _creator()
    mark_creators([sid], "test")
    did, pid = _rzp_usd(sid)
    _settled_line(importer, pid, 891500)
    assert _final(did) == "final"
    refs: list = []
    _refund(did, pid, 10000, refs, "USD")
    assert _post(did) == "reversed"
    _refund_line(importer, refs[0][0], pid, 900000)
    assert _refunded(did) == "refund_recorded"
    date_back(did, JAN + timedelta(days=9))
    with fixture_db() as conn:
        _rewrite(conn, "ledger_fx_share_settlements", "settled_at = %s WHERE donation_id = %s", JAN + timedelta(days=9), did)
    found, _ = _january()
    for key in ("refund_difference_in_period", "refund_difference_cumulative"):
        assert _amounts(found, RATE, key) == {ALL: -8500, TEST: -8500, NONE: 0}  # HyperChat's own cost


def test_a_rupee_donation_through_stripe_is_provisional_too():
    sid, _ = _creator()
    before = _base()
    did = _stripe_paid(sid, "100", "INR")
    assert _spost(did) == "recognized"
    after, lines = _until_now()
    assert _grown(before, after, "fx_provisional", RECORDS, "", 2) == {ALL: 1, NONE: 1}
    assert _grown(before, after, "fx_provisional", "provisional_inr_recognized_in_period") == {ALL: 10000, NONE: 10000}
    status = {x["key"].split("/")[0]: x["status"] for x in lines if "/gross_recognized/gross/" in x["key"]
              and x["currency"] == "INR"}
    assert status["stripe"] == "provisional" and status.get("razorpay", "final") == "final"


# ── the agency statement ─────────────────────────────────────────────────────────

def _statement(aff: str) -> tuple[dict, dict, set]:
    """(commission lines, commission position, statuses of the commission lines); it must reconcile."""
    with fixture_db() as conn:
        report = conn.execute("SELECT public.report_build_agency((SELECT agency_id FROM public.agency_affiliations "
                              "WHERE id = %s), %s, now() + interval '1 minute')", (aff, LONG_AGO)).fetchone()[0]
    assert report["reconciliation"]["ok"] is True
    rows = [x for x in report["lines"] if x["section"] == "commission"]
    lines = {x["key"]: (int(x["amount_minor"]), int(x["amount_inr_paise"])) for x in rows}
    for n in (0, 1):  # the printed lines lead from the opening to the closing
        assert lines["closing_net"][n] == (
            lines["opening_net"][n] + lines["accrued_in_period"][n] - lines["reversed_in_period"][n]
            + lines["changed_by_the_final_rate_in_period"][n] + lines["moved_for_rejected_donations_in_period"][n])
    return lines, {x["key"]: int(x["amount_minor"]) for x in report["lines"]
                   if x["section"] == "commission_position"}, {x["status"] for x in rows}


def test_an_agency_statement_shows_the_commission_a_rejection_took_and_an_approval_gave_back(started, portal):  # noqa: F811
    since = datetime.now(UTC) - timedelta(days=2)
    aff, sid = affiliation(portal, "rep-held")
    seed_rate(aff, 500, since)
    actor = _admin()
    with fixture_db() as conn:  # as agency_affiliation_activate records it
        conn.execute("UPDATE public.agency_affiliations SET state = 'active', activated_at = %s, activated_by = %s "
                     "WHERE id = %s", (since, actor, aff))
    did, _ = _one(sid)
    assert accrue(did) == "accrued"
    assert _statement(aff)[0]["closing_net"] == (500, 500)
    _moderate(did, "rejected")
    assert _sync(did) == "moved_to_held"
    lines, position, statuses = _statement(aff)
    assert lines["moved_for_rejected_donations_in_period"] == (-500, -500) and lines["closing_net"] == (0, 0)
    assert position == {"on_hold_donation_not_approved": 500} and statuses == {"final"}
    _moderate(did, "approved")
    assert _sync(did) == "moved_back"
    lines, _, _ = _statement(aff)
    assert lines["moved_for_rejected_donations_in_period"] == (0, 0) and lines["closing_net"] == (500, 500)


def test_an_agency_statement_shows_what_the_final_rate_changed(importer, portal):  # noqa: F811
    aff, sid = affiliation(portal, "rep-rate-" + secrets.token_hex(3))
    seed_rate(aff, 300, datetime.now(UTC) - timedelta(days=1))
    did, pid = _rzp_usd(sid)
    assert accrue(did) == "on_hold"
    lines, _, statuses = _statement(aff)
    assert lines["changed_by_the_final_rate_in_period"] == (0, 0) and statuses == {"provisional"}
    booked = lines["closing_net"][1]
    _settled_line(importer, pid, 891500)
    assert _final(did) == "final"
    change = _final_entries(did)["commission"]
    assert change > 0 and _marker(did)[-1] == change
    lines, _, statuses = _statement(aff)
    assert lines["changed_by_the_final_rate_in_period"] == (0, change)  # the donation's own currency does not change
    assert lines["closing_net"][1] == booked + change and statuses == {"final"}
