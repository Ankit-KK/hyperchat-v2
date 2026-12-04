"""Partner Program (0073): commission accrual, shadow and fail-closed. OD-P8 is open (the ceiling ships NULL, so no rate
can be set and nothing accrues in practice): these tests seed rates as the owner, a test-only fixture.

Covered: the OD-P8-3 (a) clamp to the SNAPSHOTTED creator fee, L-AGENCY-1 (a) (0 % creators accrue nothing), the
ledger's rounding capped at the platform share, accrual stopping at termination (OD-P5) with what accrued before kept,
on_hold judged at posting time (OD-P4: suspended agency; every affiliation until G7), commission reversal following
the ledger step by step (refund after accrual, lost dispute, its revert, a hold, a reversal the ledger has not mirrored
yet), exactly-once, the grants, and the L1-L6 checker staying green."""

from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from app.ledger import check
from tests.agency.test_agency_commission_rates_db import affiliation, creator_fee
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.integration import DOMAIN, db, fixture_db, make_user, requires_db
from tests.payments.test_accounting_db import _apply, _evidence, _ref
from tests.payments.test_ledger_db import LEDGER, _check, _entries, _paid_in, _post, _refund, _sums, as_role

pytestmark = [requires_db, pytest.mark.usefixtures("accounting_active")]
ACCRUE = "SELECT public.agency_commission_post(%s)"


def seed_rate(aff: str, rate_bp: int, since: datetime) -> None:
    """TEST-ONLY: a rate row written directly by the owner, bypassing agency_commission_rate_set (which refuses every
    rate while the OD-P8 ceiling is NULL, and only accepts future starts)."""
    actor = make_user("acc-rate-" + aff[:8] + DOMAIN, role="admin")
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.agency_commission_rates (affiliation_id, agency_id, rate_bp, effective_from, "
                     "set_by, reason, created_at) SELECT a.id, a.agency_id, %s, %s, %s, 'test fixture', %s "
                     "FROM public.agency_affiliations a WHERE a.id = %s",
                     (rate_bp, since, actor, since - timedelta(seconds=1), aff))


def accrue(did: str) -> str:
    with as_role(LEDGER) as conn:
        return conn.execute(ACCRUE, (did,)).fetchone()[0]


def accrual(did: str) -> tuple | None:
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT c.rate_bp, c.fee_bp, c.applied_bp, c.amount_minor, c.amount_inr_paise, c.state, "
                            "c.hold_reason, l.amount_minor, l.amount_inr_paise, l.rate_bp, l.agreement_id::text "
                            "FROM public.agency_commission_accruals c JOIN public.ledger_entries l "
                            "ON l.id = c.ledger_entry_id AND l.donation_id = c.donation_id "
                            "AND l.entry_kind = 'agency_commission_accrued' WHERE c.donation_id = %s",
                            (did,)).fetchone()


def net(did: str) -> tuple[int, int]:
    """The commission net of its reversals, (minor, inr), from the ledger."""
    s = _sums(did)
    k, ki = s.get(("agency_commission_accrued", "commission"), (0, 0))
    rk, rki = s.get(("component_reversal", "commission"), (0, 0))
    return k - rk, ki - rki


def expected(did: str, bp: int) -> tuple[int, int]:
    """The accrual rule replayed on what remains (the reference: app.ledger.check's rounding)."""
    s = _sums(did)
    (g, gi), (p, pi) = s[("gross_recognized", "gross")], s[("platform_allocation", "platform")]
    rg, rgi = s.get(("component_reversal", "gross"), (0, 0))
    rp, rpi = s.get(("component_reversal", "platform"), (0, 0))
    return min(check.tds_share(g - rg, bp), p - rp), min(check.tds_share(gi - rgi, bp), pi - rpi)


def recognized(streamer: str, amount: str, at: datetime | None = None) -> tuple[str, str]:
    did, pid = _paid_in(streamer, amount, amount, "INR", at=at)
    assert _post(did) == "recognized"
    return did, pid


def test_clamp_rounding_cap_hold_and_exactly_once(portal):  # noqa: F811
    aff, streamer = affiliation(portal, "acc-main")
    now = datetime.now(UTC)
    seed_rate(aff, 1100, now - timedelta(days=1))  # 11 %: equal to the default fee
    creator_fee(streamer, 1000, 1, make_user("acc-fee-root" + DOMAIN, role="admin"))  # the fee falls to 10 % in 1 day
    later = now + timedelta(days=2)
    donations = {amount: recognized(streamer, amount)[0] for amount in ("0.50", "1.05", "12.34", "999.99")}
    cut = recognized(streamer, "100.00", at=later)[0]  # checkout after the fee cut: snapshot fee 1000

    assert accrue(cut) == "on_hold"  # no affiliation is active until G7: every accrual is held
    assert accrue(cut) == "unchanged"
    assert accrual(cut) == (1100, 1000, 1000, 1000, 1000, "on_hold", "affiliation_not_active", 1000, 1000, 1000, aff)

    with as_role(LEDGER) as conn:
        counts = conn.execute("SELECT public.agency_commission_post_pending(1000)").fetchone()[0]
    assert counts.get("on_hold", 0) >= len(donations)
    for amount, did in donations.items():
        g = round(float(amount) * 100)
        platform = _sums(did)[("platform_allocation", "platform")][0]
        k = min(check.tds_share(g, 1100), platform)  # the ledger's rounding, capped at the platform share
        assert accrual(did) == (1100, 1100, 1100, k, k, "on_hold", "affiliation_not_active", k, k, 1100, aff), amount
    # 0.50 at 11 % = 5.5 -> 6 paise, but the platform share is 50 - round(44.5) = 5: the cap binds
    assert accrual(donations["0.50"])[3] == 5

    report = _check()
    assert report["invariants"]["L2"]["ok"] and report["invariants"]["L4"]["ok"], report

    with db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(ACCRUE, (cut,))
    with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):  # append-only, the owner too
        conn.execute("UPDATE public.agency_commission_accruals SET state = 'accrued' WHERE donation_id = %s", (cut,))


def test_zero_fee_suspension_refund_and_termination(portal):  # noqa: F811
    aff, streamer = affiliation(portal, "acc-edge")
    now = datetime.now(UTC)
    seed_rate(aff, 500, now - timedelta(days=1))
    root = make_user("acc-edge-root" + DOMAIN, role="admin")
    creator_fee(streamer, 0, 1, root)
    before, before_pid = recognized(streamer, "200.00")
    refunded, pid = recognized(streamer, "300.00")
    held, _ = recognized(streamer, "400.00")
    zero, _ = recognized(streamer, "500.00", at=now + timedelta(days=2))  # snapshot fee 0 %

    assert accrue(zero) == "zero_fee" and accrual(zero) is None  # L-AGENCY-1 (a)

    _refund(refunded, pid, 10000, [])  # PAY-15 moved; the ledger has not mirrored it yet
    assert accrue(refunded) == "reversal_pending" and accrual(refunded) is None
    assert _post(refunded) == "reversed"
    assert accrue(refunded) == "on_hold_reversed" and net(refunded) == expected(refunded, 500) == (1000, 1000)

    with fixture_db() as conn:
        agency = conn.execute("SELECT agency_id FROM public.agency_affiliations WHERE id = %s", (aff,)).fetchone()[0]
        conn.execute("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency,))
    assert accrue(held) == "on_hold" and accrual(held)[6] == "agency_suspended"
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'active' WHERE id = %s", (agency,))
        # termination as 0070 records it (its definer and step-up route are tested there)
        conn.execute("UPDATE public.agency_affiliations SET state = 'terminated', terminated_at = now(), "
                     "terminated_by = %s, termination_cause = 'admin_decision' WHERE id = %s", (root, aff))
    after, _ = recognized(streamer, "600.00", at=now + timedelta(hours=1))
    assert accrue(after) == "no_rate" and accrual(after) is None  # OD-P5: accrual stops at termination
    assert accrue(before) == "on_hold"  # a checkout before termination still accrues; nothing is cancelled
    assert accrual(held)[6] == "agency_suspended"

    # a refund AFTER accrual: the commission follows the ledger's reversal, so L2 stays green
    assert accrual(before)[3] == 1000  # 200.00 at min(500, 1100) bp
    _refund(before, before_pid, 20000, [])
    assert accrue(before) == "reversal_pending"
    assert _post(before) == "reversed" and accrue(before) == "reversed" and accrue(before) == "unchanged"
    assert net(before) == (0, 0)
    report = _check()
    assert report["invariants"]["L2"]["ok"] and report["invariants"]["L4"]["ok"], report


def test_commission_follows_a_lost_dispute_its_revert_and_a_hold(portal):  # noqa: F811
    """Rate = fee (11 %): the cap binds on odd remainders. Each ledger step gets exactly one commission step (a zero or
    negative one included), and the net always equals the rule replayed on what remains."""
    aff, streamer = affiliation(portal, "acc-disp")
    seed_rate(aff, 1100, datetime.now(UTC) - timedelta(days=1))
    did, pid = recognized(streamer, "100.05")
    assert accrue(did) == "on_hold" and net(did) == expected(did, 1100)
    ref = _ref("dispute")
    _evidence(did, pid, "dispute", ref, "lost", deducted=2501, at=1)
    assert _apply(did, 2501, refs=(ref,)) == "evaluation" and _post(did) == "reversed"
    with as_role(LEDGER) as conn:  # the pending scan finds the unmirrored step
        assert conn.execute("SELECT public.agency_commission_post_pending(10)").fetchone()[0].get("reversed") == 1
    assert net(did) == expected(did, 1100)
    _evidence(did, pid, "dispute", ref, "won", deducted=2501, at=2, phase="pre_arbitration")
    assert _apply(did, 0) == "evaluation" and _post(did) == "reversed"
    assert accrue(did) == "reversed" and net(did) == expected(did, 1100) == (accrual(did)[3], accrual(did)[4])
    _evidence(did, pid, "dispute", ref, "lost", deducted=2501, at=3, phase="arbitration")
    assert _apply(did, 2501, refs=(ref,)) == "evaluation" and _post(did) == "reversed"
    assert accrue(did) == "reversed" and net(did) == expected(did, 1100)
    steps = [r[2] for r in _entries(did) if r[0] == "component_reversal" and r[1] == "commission"]
    assert len(steps) == 3 and steps[1] == -steps[0] and steps[2] == steps[0]

    other, other_pid = recognized(streamer, "50.00")
    _refund(other, other_pid, 2500, [])
    assert _apply(other, None, hold="H-CONFLICT") == "hold"
    assert accrue(other) == "held" and accrual(other) is None  # frozen while PAY-15 holds it, as the ledger
    report = _check()
    assert report["invariants"]["L2"]["ok"] and report["invariants"]["L4"]["ok"], report
