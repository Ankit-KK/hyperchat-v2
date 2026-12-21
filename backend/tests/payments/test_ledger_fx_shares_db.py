"""0122 on PostgreSQL (Q-10): the creator's and the platform's INR at the evidenced final rate.

Settlement evidence is imported through #345's real path (its `importer` fixture), refunds go through PAY-15's own
functions, and every expected figure is recomputed here from the approved rule (app.ledger.check), never read back."""

import re
import secrets
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
import pytest

from app.ledger import check, shadow
from tests.agency.test_agency_commission_accrual_db import accrue, seed_rate
from tests.agency.test_agency_commission_rates_db import affiliation
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.integration import db, fixture_db, requires_db
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_db import ROLES, _check, _post, _refund, _set_rate
from tests.payments.test_ledger_fx_settlement_db import (PROVISIONAL, _clean_fx, _record,  # noqa: F401
                                                         _rzp_usd, _settle, _settled_line)
from tests.payments.test_ledger_payout_db import _build, _now
from tests.payments.test_ledger_settlement_db import _clean, importer  # noqa: F401 (fixtures)
from tests.payments.test_ledger_shadow_db import _run, _v1
from tests.payments.test_ledger_stripe_db import _rate, _spost, _stripe_paid
from tests.payments.test_payout_batches_db import _close, _earn, _lines, gate_open  # noqa: F401 (autouse fixture)
from tests.payments.test_payout_batches_db import _creator as _payout_creator
from tests.stepup.test_stepup_db import verifier  # noqa: F401 (importer's fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
FINAL = "SELECT public.ledger_fx_shares_settle(%s)"
WALK = "SELECT public.ledger_fx_shares_settle_pending(%s)"
TABLES = ("ledger_fx_settlement_conflicts", "ledger_fx_share_settlements")
GROSS = 10000  # 100.00 USD


@pytest.fixture(autouse=True)
def _clean_shares(_clean_fx):  # noqa: F811 (set up after it, so torn down before it: these rows reference its records)
    yield
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER ledger_entries_append_only")
        conn.execute("DELETE FROM public.ledger_entries WHERE donation_id IN "
                     "(SELECT donation_id FROM public.ledger_fx_share_settlements)")
        conn.execute("ALTER TABLE public.ledger_entries ENABLE TRIGGER ledger_entries_append_only")
        for t in TABLES:
            conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER {t}_append_only")
            conn.execute(f"DELETE FROM public.{t}")
            conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER {t}_append_only")


def _final(did: str) -> str:
    with fixture_db() as conn:
        return conn.execute(FINAL, (did,)).fetchone()[0]


def _forget(sql: str, table: str, *params) -> None:
    """TEST-ONLY: delete append-only rows, as a restore to an earlier point loses them."""
    with fixture_db() as conn, conn.transaction():
        conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_append_only")
        conn.execute(f"DELETE FROM public.{table} WHERE {sql}", params)
        conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER {table}_append_only")


def _shares(gross: int, fee: int = 1100) -> dict:
    creator = check.creator_share(gross, fee, 0)
    return {"gross": gross, "creator": creator, "tds": 0, "platform": gross - creator}


def _left(gross: int, reversed_minor: int) -> int:
    return gross - gross * reversed_minor // GROSS


def _net(did: str) -> dict:
    with fixture_db() as conn:
        rows = dict(conn.execute(
            "SELECT component, sum(CASE WHEN entry_kind = 'component_reversal' THEN -amount_inr_paise ELSE "
            "amount_inr_paise END)::bigint FROM public.ledger_entries WHERE donation_id = %s AND component <> 'fx' "
            "GROUP BY component", (did,)).fetchall())
    return rows


def _final_entries(did: str) -> dict:
    with fixture_db() as conn:
        rows = conn.execute("SELECT component, amount_inr_paise, amount_minor, source_version = (SELECT id FROM "
                            "public.ledger_fx_settlements s WHERE s.donation_id = l.donation_id) FROM "
                            "public.ledger_entries l WHERE donation_id = %s AND entry_kind = 'fx_final_share'",
                            (did,)).fetchall()
    assert all(minor == 0 and cited for _, _, minor, cited in rows)
    return {component: inr for component, inr, _, _ in rows}


def _marker(did: str) -> tuple | None:
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT final_gross_inr_paise, reversed_minor, gross_change_paise, creator_change_paise, "
                            "platform_change_paise, commission_change_paise FROM public.ledger_fx_share_settlements "
                            "WHERE donation_id = %s", (did,)).fetchone()


def _payable(sid: str) -> tuple[int, int]:
    """(what the figures pay, what they withhold), read as the read-only role (0111)."""
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT o_eligible_net, o_held FROM public.ledger_payout_figures(%s, now())",
                            (sid,)).fetchone()


def _assert_clean(did: str) -> None:
    found = {k: v["donations"] for k, v in _check()["invariants"].items() if did in v.get("donations", ())}
    assert found == {}


# ── higher, lower and equal rate ────────────────────────────────────────────────

@pytest.mark.parametrize("gross", [891500, 889900, PROVISIONAL])
def test_both_shares_move_to_the_final_rate_once_and_only_then_become_payable(importer, gross):  # noqa: F811
    sid = _creator()
    did, pid = _rzp_usd(sid)
    before, after = _shares(PROVISIONAL), _shares(gross)
    assert _net(did) == before and _payable(sid) == (0, before["creator"])
    assert _final(did) == "awaiting_evidence"
    _settled_line(importer, pid, gross, fee=25000, tax=4500)  # fees and tax are never FX
    assert _settle(did) in ("settled", "settled_zero")
    assert _net(did) == before and _payable(sid) == (0, before["creator"])  # the record alone pays nothing

    assert _final(did) == "final"
    assert _net(did) == after and _payable(sid) == (after["creator"], 0)
    change = {k: after[k] - before[k] for k in after}
    assert _final_entries(did) == {k: v for k, v in change.items() if v}
    assert _marker(did) == (gross, 0, change["gross"], change["creator"], change["platform"], 0)
    assert _final(did) == "already_final" and _net(did) == after
    assert _record(did)[3:8:2] == (PROVISIONAL, gross, gross - PROVISIONAL)  # both rates stay readable side by side
    _assert_clean(did)


def test_the_shadow_comparison_reads_the_final_figures_with_the_final_rate(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)

    def read() -> tuple:
        with fixture_db() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            (row,) = [r for r in cur.execute(shadow.V2_ROWS).fetchall() if r["donation"] == did]
        assert shadow._convert(GROSS, row["rate"]) == row["gross_inr"]
        return row["final"], row["rate"], row["rate_id"] is None, row["gross_inr"], row["creator_inr"]

    assert read()[0] is False and read()[3] == PROVISIONAL
    assert _final(did) == "final"
    assert read() == (True, Decimal("89.15"), True, 891500, _shares(891500)["creator"])
    # the whole report, read as hyperchat_readonly: V1's static rate against the final one, explained and complete
    with fixture_db() as conn:
        slug = conn.execute("SELECT s.streamer_slug FROM public.streamers s JOIN public.donations d ON d.streamer_id "
                            "= s.id WHERE d.id = %s", (did,)).fetchone()[0]
    v1 = _v1({slug: [pid]})
    v1["transactions"][0].update(currency="USD", amount_inr="8907.40", net_amount_inr="7927.59")
    v1["currency_rates"] = [{"currency": "USD", "rate": "89.074"}]
    report = _run(v1)
    (row,) = [d for p in report["periods"] if p["creator"] == slug for d in p["donations"]]
    assert row["class"] == "explained_difference" and row["fx"]["v2_basis"] == "evidenced settlement rate (0122)"
    assert row["fx"]["delta_inr"] == {"gross_inr": 760, "creator_inr": _shares(891500)["creator"] - 792759}
    assert not [p for p in report["v2_ledger"]["postings"] if p["creator"] == slug]
    assert not [b for b in report["blocked"] if b["creator"] == slug]


@pytest.mark.parametrize("lost", ["shares", "record_too"])
def test_a_restore_that_lost_the_final_shares_writes_the_same_ones_again(importer, lost):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _refund(did, pid, 3333, [], "USD")
    assert _post(did) == "reversed"
    _settled_line(importer, pid, 889900)
    assert _final(did) == "final"
    marker, entries, net, record = _marker(did), _final_entries(did), _net(did), _record(did)[3:8]
    kinds = ["fx_final_share"] + (["fx_settlement_adjustment"] if lost == "record_too" else [])
    _forget("donation_id = %s", "ledger_fx_share_settlements", did)
    _forget("donation_id = %s AND entry_kind = ANY(%s)", "ledger_entries", did, kinds)
    if lost == "record_too":
        _forget("donation_id = %s", "ledger_fx_settlements", did)
    assert _net(did) == _shares(_left(PROVISIONAL, 3333))
    assert _final(did) == "final"
    assert (_marker(did), _final_entries(did), _net(did), _record(did)[3:8]) == (marker, entries, net, record)
    _assert_clean(did)


def test_a_zero_fee_creator_gets_the_whole_difference(importer):  # noqa: F811
    sid = _creator()
    _set_rate(sid, 0)
    did, pid = _rzp_usd(sid)
    assert _net(did)["platform"] == 0
    _settled_line(importer, pid, 891500)
    assert _final(did) == "final"
    assert _final_entries(did) == {"gross": 760, "creator": 760} and _net(did) == _shares(891500, 0)
    _assert_clean(did)


# ── refunds before and after ────────────────────────────────────────────────────

@pytest.mark.parametrize("gross", [891500, 889900])
@pytest.mark.parametrize("before, after", [((), (3333, 10000)), ((5000,), (10000,)), ((3333,), (3334, 6667, 10000)),
                                           ((10000,), ())])
def test_a_refund_before_and_after_the_final_rate_always_leaves_the_rule_on_what_remains(importer, gross, before, after):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    refs: list = []
    for total in before:
        _refund(did, pid, total, refs, "USD")
        assert _post(did) == "reversed" and _net(did) == _shares(_left(PROVISIONAL, total))
    _settled_line(importer, pid, gross)
    assert _final(did) == "final"
    assert _net(did) == _shares(_left(gross, before[-1] if before else 0))
    assert _marker(did)[:2] == (gross, before[-1] if before else 0)
    _assert_clean(did)
    for total in after:
        _refund(did, pid, total, refs, "USD")
        assert _post(did) == "reversed" and _net(did) == _shares(_left(gross, total))
        assert _post(did) == "unchanged"
        _assert_clean(did)
    assert set(_net(did).values()) == {0}  # a full refund leaves nothing with anyone
    assert _final(did) == "already_final"


def test_a_refund_the_ledger_has_not_posted_or_a_hold_makes_it_wait(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    _refund(did, pid, 5000, [], "USD")
    assert _final(did) == "reversal_pending" and _marker(did) is None and _final_entries(did) == {}
    assert _record(did) is not None  # the evidenced rate itself is recorded
    assert _post(did) == "reversed"
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        conn.execute("UPDATE public.donation_reversals SET hold = 'H-CONFLICT' WHERE donation_id = %s", (did,))
        assert conn.execute(FINAL, (did,)).fetchone()[0] == "held"
    assert _final(did) == "final" and _net(did) == _shares(_left(891500, 5000))


def test_two_runs_at_once_move_the_shares_once(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    start, out = threading.Barrier(2), []

    def run():
        start.wait(timeout=10)
        out.append(_final(did))

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert sorted(out) == ["already_final", "final"] and _net(did) == _shares(891500)


def test_the_walker_follows_the_records_and_a_waiting_donation_holds_back_nobody(importer):  # noqa: F811
    sid = _creator()
    (waits, p1), (first, p2), (second, p3) = _rzp_usd(sid), _rzp_usd(sid), _rzp_usd(sid)
    for pid in (p1, p2, p3):
        _settled_line(importer, pid, 891500)
    with fixture_db() as conn:
        assert conn.execute(WALK, (1000,)).fetchone()[0] == {}  # no record yet: 0098's walker comes first
        for did in (waits, first, second):  # as 0098 wrote them before 0122
            assert conn.execute("SELECT public.ledger_fx_settle(%s)", (did,)).fetchone()[0] == "settled"
        _refund(waits, p1, 5000, [], "USD")
        assert conn.execute(WALK, (1,)).fetchone()[0] == {"reversal_pending": 1, "final": 1}
        assert conn.execute(WALK, (1000,)).fetchone()[0] == {"reversal_pending": 1, "final": 1}
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            conn.execute(WALK, (0,))
    assert _marker(waits) is None and _marker(first) and _marker(second)


# ── agency commission (open owner question: both ways, stored rate, capped) ──────

@pytest.mark.parametrize("gross", [891500, 889900])
def test_commission_follows_the_final_share_and_a_later_refund_is_still_mirrored(importer, portal, gross):  # noqa: F811
    aff, sid = affiliation(portal, "fxshare-" + secrets.token_hex(3))
    seed_rate(aff, 1100, datetime.now(UTC) - timedelta(days=1))  # equal to the fee: the cap binds
    did, pid = _rzp_usd(sid)
    late, late_pid = _rzp_usd(sid)  # accrued only after its final rate
    assert accrue(did) == "on_hold"
    refs: list = []
    _refund(did, pid, 2500, refs, "USD")
    assert (_post(did), accrue(did)) == ("reversed", "reversed")
    with fixture_db() as conn:  # a settlement record's id above every refund event's: it must never look like a refund
        conn.execute("SELECT setval(pg_get_serial_sequence('public.ledger_fx_settlements', 'id'), 1000000000 + "
                     "nextval(pg_get_serial_sequence('public.ledger_fx_settlements', 'id')) % 1000000000)")

    def commission(reversed_minor: int) -> int:
        left = _left(gross, reversed_minor)
        return min(check.tds_share(left, 1100), _shares(left)["platform"])

    for d, p in ((did, pid), (late, late_pid)):
        _settled_line(importer, p, gross)
        assert _final(d) == "final"
    assert _net(did)["commission"] == commission(2500) and accrue(did) == "unchanged"
    assert "commission" not in _net(late) and accrue(late) == "on_hold" and _net(late)["commission"] == commission(0)
    _refund(did, pid, 6000, refs, "USD")
    assert (_post(did), accrue(did)) == ("reversed", "reversed") and _net(did)["commission"] == commission(6000)
    with fixture_db() as conn:
        margins = conn.execute("SELECT gross_inr_paise, platform_inr_paise, commission_inr_paise FROM "
                               "public.agency_commission_margins(NULL) WHERE affiliation_id = %s", (aff,)).fetchone()
    assert margins == (_left(gross, 6000) + gross, _shares(_left(gross, 6000))["platform"] + _shares(gross)["platform"],
                       commission(6000) + commission(0))
    _refund(did, pid, 10000, refs, "USD")
    assert (_post(did), accrue(did)) == ("reversed", "reversed") and set(_net(did).values()) == {0}
    for d in (did, late):
        _assert_clean(d)


# ── payouts ─────────────────────────────────────────────────────────────────────

def test_only_the_unsettled_donation_is_withheld_and_a_later_difference_goes_to_the_next_payout(importer):  # noqa: F811
    sid, _ = _payout_creator()
    _earn(sid, 100)  # 100.00 INR: 89.00
    did, pid = _rzp_usd(sid)
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    _, batch = _close(as_of)
    assert _lines(batch)[sid] == (8900, None, "4321")  # paid for the INR donation, not excluded for the foreign one
    _settled_line(importer, pid, 889900)
    assert _final(did) == "final"
    later = _now()
    _, instruction = _build(sid, later)
    with fixture_db() as conn:
        assert conn.execute("SELECT amount_inr_paise FROM public.ledger_payout_instructions WHERE id = %s",
                            (instruction,)).fetchone()[0] == _shares(889900)["creator"]


def test_evidence_that_changes_after_the_final_rate_withholds_the_donation_again(importer):  # noqa: F811
    sid = _creator()
    did, pid = _rzp_usd(sid)
    _settled_line(importer, pid, 891500)
    assert _final(did) == "final"
    final = _shares(891500)["creator"]
    assert _payable(sid) == (final, 0)
    _settled_line(importer, pid, 891000)
    with fixture_db() as conn:  # 0098's own walker notices it
        assert conn.execute("SELECT public.ledger_fx_settle_pending(1000)").fetchone()[0].get("refused_conflict") == 1
    assert _payable(sid) == (0, final) and _final(did) == "refused_conflict"
    assert _net(did) == _shares(891500)  # nothing is overwritten


def test_a_stripe_donation_waits_for_its_record_and_its_poster_carries_the_same_final_reversal():
    sid = _creator()
    did = _stripe_paid(sid, rate_id=_rate("89.074"))
    assert _spost(did) == "recognized" and _final(did) == "awaiting_settlement_record"
    paid, _ = _payable(sid)
    assert paid == 0
    with fixture_db() as conn:  # 0124 brings Stripe's evidence; until then the shared text is the proof
        bodies = [conn.execute("SELECT prosrc FROM pg_proc WHERE proname = %s", (n,)).fetchone()[0]
                  for n in ("ledger_post_donation", "ledger_post_stripe_donation")]
    blocks = [re.search(r"SELECT f\.final_gross_inr_paise.*?END IF;", b, re.S).group(0) for b in bodies]
    assert blocks[0] == blocks[1]


# ── least privilege ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("role", ROLES)
def test_no_runtime_role_settles_shares_or_writes_and_only_readonly_reads(role):
    with fixture_db() as conn:
        for f in ("public.ledger_fx_shares_settle(uuid)", "public.ledger_fx_shares_settle_pending(integer)"):
            assert not conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, f)).fetchone()[0]
        for t in TABLES:
            assert conn.execute("SELECT has_table_privilege(%s, %s, 'SELECT'), has_table_privilege(%s, %s, "
                                "'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')",
                                (role, f"public.{t}") * 2).fetchone() == (role == "hyperchat_readonly", False)


@pytest.mark.parametrize("table", TABLES)
def test_the_records_are_append_only_for_the_owner_too(importer, table):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    assert _final(did) == "final"
    _settled_line(importer, pid, 891000)
    assert _final(did) == "refused_conflict"  # one row in each table
    for sql in (f"UPDATE public.{table} SET settlement_id = settlement_id", f"DELETE FROM public.{table}",
                f"TRUNCATE public.{table}"):
        with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
            conn.execute(sql)
