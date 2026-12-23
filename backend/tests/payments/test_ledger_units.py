"""Shared ledger L1 without a database: the approved OD-L1 rule (owner 2026-12-03) against the V1 findings and an
independent Decimal reference, the checker's classification (app.ledger.check.evaluate), and CR-02's boundary (no
module outside app.ledger names a ledger relation or writer, so no creator surface can read it)."""

import re
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pytest

from app.ledger import check

APP = Path(__file__).resolve().parents[2] / "app"


# ── the rule ─────────────────────────────────────────────────────────────────────

def reference(gross_minor: int, fee_bp: int, tds_bp: int) -> tuple[int, int, int]:
    """An independent statement of OD-L1 (Decimal, ROUND_HALF_UP = half away from zero for non-negative amounts):
    (creator, tds, platform) in minor units."""
    g = Decimal(gross_minor)
    creator = int((g * (10000 - fee_bp - tds_bp) / 10000).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    tds = int((g * tds_bp / 10000).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return creator, tds, gross_minor - creator - tds


def allocate(gross_minor: int, fee_bp: int, tds_bp: int) -> tuple[int, int, int]:
    c, t = check.creator_share(gross_minor, fee_bp, tds_bp), check.tds_share(gross_minor, tds_bp)
    return c, t, gross_minor - c - t


# G5 findings §1 (V1's own figures, checked by hand by the coordinator): gross -> (V1 creator, V1 fee) at 11 %, TDS 0
FINDINGS = [(10000, 8900, 1100), (9999, 8899, 1100), (10001, 8901, 1100), (2550, 2270, 280), (10199, 9077, 1122),
            (123456, 109876, 13580)]


@pytest.mark.parametrize("gross, creator, platform", FINDINGS)
def test_the_rule_reproduces_v1s_figures(gross, creator, platform):
    assert allocate(gross, 1100, 0) == (creator, 0, platform)


def test_the_rule_reproduces_v1s_batch_example():
    """Findings §1: the six donations' creator nets sum to 1,479.23, one paisa above a flat 89 % of their total."""
    assert sum(c for _, c, _ in FINDINGS) == 147923


@pytest.mark.parametrize("gross, fee, tds, expect", [
    (50, 1100, 0, (45, 0, 5)),            # 0.50: creator 44.5 rounds half away from zero to 45
    (150, 1100, 0, (134, 0, 16)),          # 1.50: creator 133.5 -> 134
    (9999, 0, 0, (9999, 0, 0)),            # a 0 % creator keeps everything
    (9999, 1000, 0, (8999, 0, 1000)),      # 10 %: 8999.1 -> 8999
    (9999, 1100, 100, (8799, 100, 1100)),  # TDS 1 %: creator 8799.12 -> 8799, TDS 99.99 -> 100
    (12345, 1100, 50, (10925, 62, 1358)),  # TDS 0.5 %: 61.725 -> 62
    (1, 1100, 0, (1, 0, 0)),               # one paisa: 0.89 -> 1, the platform gets nothing
    (0, 1100, 0, (0, 0, 0)),
])
def test_boundary_cases(gross, fee, tds, expect):
    assert allocate(gross, fee, tds) == expect == reference(gross, fee, tds)


@pytest.mark.parametrize("fee, tds", [(1100, 0), (1000, 0), (0, 0), (500, 0), (1100, 100), (1100, 500), (0, 1000)])
def test_the_rule_equals_an_independent_reference_exhaustively(fee, tds):
    assert all(allocate(g, fee, tds) == reference(g, fee, tds) for g in range(0, 20001))


@pytest.mark.parametrize("fee", [1100, 1000, 500, 0, 1, 10000])
def test_with_tds_zero_every_cumulative_reversal_stays_inside_its_slice(fee):
    """The complement rule (original minus the rule on what remains) at every reversal R of every small gross: each
    component's cumulative reversal is between 0 and its original, they sum to R, and R = gross reverses all of it."""
    for g in range(0, 1201):
        c, t, p = allocate(g, fee, 0)
        assert p >= 0
        for r in range(0, g + 1):
            c2, t2, p2 = allocate(g - r, fee, 0)
            assert 0 <= c - c2 <= c and t - t2 == 0 and 0 <= p - p2 <= p and (c - c2) + (p - p2) == r
        assert allocate(0, fee, 0) == (0, 0, 0)


def test_with_tds_above_zero_the_complement_can_leave_a_slice():
    """Why the writer refuses ('refused_rule_bounds') with TDS > 0 until the owner decides the TDS reversal rule
    (L-TDS-1): gross 0.50 at 11 % and TDS 1 % allocates (44, 1, 5); after a 0.01 refund the rule on 0.49 gives
    (43, 0, 6), so the platform's slice would grow. Allocation itself can go negative for a 0 % fee with TDS."""
    assert allocate(50, 1100, 100) == (44, 1, 5) and allocate(49, 1100, 100) == (43, 0, 6)
    assert allocate(50, 0, 100) == (50, 1, -1)


# ── the checker ──────────────────────────────────────────────────────────────────

def row(**over) -> dict:
    """A consistent donation: 10000 gross (100.00 INR) at the default 11 % / TDS 0 (creator 8900, platform 1100), and a
    2500 reversal mirrored from PAY-15 event 7 (the rule on the remaining 7500 gives 6675, so creator reverses 2225)."""
    base = {"donation_id": "d1", "streamers": 1, "streamer_id": "s1", "payments": 1, "provider_payment_id": "pay_A",
            "provenances": 1, "provider": "razorpay", "account": "primary", "currency": "INR", "recognitions": 4,
            "snapshots": 1, "fee_bp": 1100, "tds_bp": 0, "t": 0, "t_inr": 0, "rt": 0, "rt_inr": 0,
            "g": 10000, "g_inr": 10000, "p": 1100, "p_inr": 1100, "c": 8900, "c_inr": 8900, "k": 0, "k_inr": 0,
            "rg": 2500, "rg_inr": 2500, "rp": 275, "rp_inr": 275, "rc": 2225, "rc_inr": 2225, "rk": 0, "rk_inr": 0,
            "last_source": 7, "target": 2500, "found": True, "d_streamer": "s1", "payment_status": "success",
            "payment_provider": "razorpay", "payment_account": "primary", "d_payment": "pay_A", "d_currency": "INR",
            "imported": False, "d_gross": 10000, "d_gross_inr": 10000, "want_rg_inr": 2500, "pay15_applied": 2500,
            "pay15_hold": None, "pay15_event": 7, "fg_inr": 0, "fp_inr": 0, "fc_inr": 0, "ft_inr": 0, "fk_inr": 0,
            "final_inr": None, "final_unfounded": False, "moderation_status": "approved", "move_is_last": None,
            **{f"m{k}{u}": 0 for k in "cptkh" for u in ("", "_inr")}}
    return {**base, **over}


def failing(rows, unrecognized=0) -> dict:
    report = check.evaluate(rows, unrecognized)
    return {k: v["donations"] for k, v in report["invariants"].items() if not v["ok"]}


def test_a_consistent_ledger_passes_and_the_digest_is_stable():
    report = check.evaluate([row()], 0)
    assert report["ok"] and failing([row()]) == {}
    assert check.with_digest(report)["digest"] == check.with_digest(check.evaluate([row()], 0))["digest"]


@pytest.mark.parametrize("over, invariant", [
    ({"c": 8901}, "L1"),                              # gross != creator + tds + platform
    ({"c": 8901, "p": 1099}, "L1"),                   # sums, but not the approved rule (8900 at 11 %)
    ({"fee_bp": 1000}, "L1"),                         # the allocation is not the rule at the snapshotted rate
    ({"snapshots": 2}, "L1"),                         # two different rate snapshots on one donation
    ({"rc_inr": 2226}, "L1"),                         # a reversal step's INR does not split exactly
    ({"rc": 2226, "rp": 274}, "L1"),                  # sums, but not the original minus the rule on what remains
    ({"rc": 9000, "rp": -6500}, "L1"),                # a slice goes negative net of reversals
    ({"recognitions": 3}, "L1"),
    ({"k": 1200}, "L2"),                              # commission above the platform slice
    ({"k": 0, "rk": 5}, "L2"),                        # a negative commission net of reversals
    ({"rg": 2400, "rp": 175}, "L3"),                  # the gross reversal is not the target it was posted to
    ({"want_rg_inr": 2499}, "L3"),                    # INR is not PAY-15's figure
    ({"pay15_applied": 3000, "pay15_event": 7}, "L3"),  # PAY-15 moved without a newer event: not lag, a defect
    ({"found": False}, "L4"),
    ({"payment_status": "failed"}, "L4"),
    ({"d_streamer": "s2"}, "L4"),
    ({"d_payment": "pay_B"}, "L4"),
    ({"payments": 2}, "L4"),
    ({"d_gross_inr": 9999}, "L4"),
    ({"imported": True}, "L6"),
    ({"mh": 100, "mc": -99}, "L9"),                   # a move that is not balanced
    ({"mh_inr": -100, "mc_inr": 100}, "L9"),          # less than nothing is held
    ({"moderation_status": "rejected", "move_is_last": True, "mh": 6675, "mc": -6675}, "L9"),  # the platform kept its share
])
def test_each_invariant_is_flagged(over, invariant):
    assert invariant in failing([row(**over)])


def test_lag_and_holds_are_reported_never_as_violations():
    behind = row(donation_id="d2", pay15_applied=5000, pay15_event=9)
    held = row(donation_id="d3", pay15_applied=5000, pay15_hold="H-CONFLICT")
    report = check.evaluate([row(), behind, held], unrecognized=4)
    assert report["ok"]
    assert report["behind"] == {"unrecognized": 4, "reversal_lag": 1, "reversal_lag_donations": ["d2"]}
    assert report["held"] == {"count": 1, "donations": ["d3"]}
    assert report["invariants"]["L5"]["not_applicable"]


def test_findings_list_is_capped_but_counted():
    rows = [row(donation_id=f"d{i:04d}", imported=True) for i in range(check.MAX_LISTED + 5)]
    l6 = check.evaluate(rows, 0)["invariants"]["L6"]
    assert l6["count"] == check.MAX_LISTED + 5 and len(l6["donations"]) == check.MAX_LISTED


def stripe_row(**over) -> dict:
    """A consistent non-INR Stripe donation (0083): USD 100.00 at 89.074 with its provisional FX record."""
    usd = {"provider": "stripe", "account": "stripe", "payment_provider": "stripe", "payment_account": "stripe",
           "currency": "USD", "d_currency": "USD", "fx": True, "fx_minor": 10000, "fx_inr": 10000,
           "fx_rate_id": 9, "fx_rate": Decimal("89.074"), "d_rate_id": 9, "d_rate": Decimal("89.074")}
    return row(**{**usd, **over})


@pytest.mark.parametrize("over", [{"fx": False}, {"fx_inr": 9999}, {"fx_minor": 1}, {"fx_rate_id": 8},
                                  {"fx_rate": Decimal("89.075")}])
def test_l7_a_stripe_recognition_needs_its_own_matching_fx_record(over):
    assert failing([stripe_row()]) == {}
    assert failing([stripe_row(**over)]) == {"L7": ["d1"]}


def test_l7_no_fx_record_on_razorpay_or_inr_and_none_without_its_recognition():
    assert failing([row(fx=True)]) == {"L7": ["d1"]}
    assert failing([stripe_row(currency="INR", d_currency="INR", fx=False)]) == {}
    assert check.evaluate([row()], 0, ("d9",))["invariants"]["L7"]["donations"] == ["d9"]


def test_a_refund_without_its_real_cost_is_named_and_a_difference_its_record_does_not_state_fails_l7():
    costs = ({"donation_id": "d1", "missing": True, "unfounded": False},
             {"donation_id": "d2", "missing": False, "unfounded": True},
             {"donation_id": "d3", "missing": False, "unfounded": False})
    report = check.evaluate([row()], 0, refund_costs=costs)
    assert report["refund_cost_missing"] == {"count": 1, "donations": ["d1"]}
    assert report["invariants"]["L7"]["donations"] == ["d2"] and report["ok"] is False
    assert check.evaluate([row()], 0, refund_costs=costs[:1])["ok"] is True  # missing is stated, not an error


def final_row(**over) -> dict:
    """row() once its shares are final at 104.00 INR, settled after the 25.00 refund: 78.00 left, creator 69.42."""
    return row(**{"currency": "USD", "d_currency": "USD", "final_inr": 10400, "fg_inr": 300, "fc_inr": 267,
                  "fp_inr": 33, **over})


@pytest.mark.parametrize("over, invariant", [
    ({"fg_inr": 0, "fc_inr": 0, "fp_inr": 0}, "L1"),   # final, but the shares never moved
    ({"fc_inr": 268, "fp_inr": 32}, "L1"),              # sums, but not the approved rule
    ({"final_inr": None}, "L1"),                       # moved without a settlement
    ({"fg_inr": 301}, "L3"),                           # the gross left is not the settled gross less the refund
    ({"k": 1100, "k_inr": 1100, "rk": 275, "rk_inr": 275, "fk_inr": 34}, "L2"),  # commission above the final platform
    ({"final_unfounded": True}, "L7"),
])
def test_final_shares_are_checked_on_the_settled_gross(over, invariant):
    assert failing([final_row()]) == {}
    assert invariant in failing([final_row(**over)])


def test_no_module_outside_the_ledger_package_names_a_ledger_object():
    """CR-02 (creators see gross only): the ledger is internal. Its relations and writers are named only by
    app.ledger; no route, repository, dashboard or worker module may read or call them."""
    pattern = re.compile(r"\bledger_(entries|creator_rates?\w*|post_donation|post_pending|post_stripe_\w+|fx_\w+|rule_\w+|reversal_state|holdback_apply|carry_forward|adjustment_post|settlement_record)\b")
    catalog_only = {"payments/verify.py"}  # the PAY-15 registry names them for catalog checks only (data False)
    offenders = [p.relative_to(APP).as_posix() for p in APP.rglob("*.py")
                 if p.relative_to(APP).parts[0] != "ledger" and pattern.search(p.read_text(encoding="utf-8"))]
    assert set(offenders) <= catalog_only, offenders


def test_l8_a_settlement_match_naming_no_real_recognition_is_a_violation():
    """0094: the findings are match ids; with none, L8 is ok and the report version moves with the invariant."""
    assert check.evaluate([row()], 0)["invariants"]["L8"] == {"ok": True, "count": 0, "donations": []}
    broken = check.evaluate([row()], 0, (), ("77", "5"))
    assert broken["invariants"]["L8"] == {"ok": False, "count": 2, "donations": ["5", "77"]} and not broken["ok"]
    assert check.CHECKER_VERSION == "L1.7"


def test_l10_a_hold_that_is_not_recorded_as_it_is_calculated_is_a_violation():
    assert check.evaluate([row()], 0)["invariants"]["L10"] == {"ok": True, "count": 0, "donations": []}
    report = check.evaluate([row()], 0, hold_gaps=("d2", "d1"))
    assert report["invariants"]["L10"] == {"ok": False, "count": 2, "donations": ["d1", "d2"]} and not report["ok"]
