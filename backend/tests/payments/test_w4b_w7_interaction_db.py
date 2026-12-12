"""0084 (W4 B: payout blocks, reversal alerts, gate) beside 0083 (W7: Stripe shadow postings and their reversals) on a
Stripe donation that is refunded through the real app and receive definer (signed events, as test_stripe_reversals_db).

The two meet on the same donation: 0083 mirrors PAY-15's cumulative reversal (donation_credit_events, fed by 0071) into
append-only ledger entries; 0084 only READS the evidence and the PAY-15 state, derives blocks, and writes alerts. So:
  * a pending refund blocks the payout and posts no reversal; the succeeded one releases the block and is reversed in
    the ledger exactly once;
  * running the reversal monitor, the gate and the block rows (any number of times) never writes a ledger entry or a
    credit event, and the ledger poster never changes a block or an alert;
  * the ledger's own checker stays green throughout."""

import pytest

from tests.integration import db, fixture_db, requires_db
from tests.payments.test_ledger_db import _check, _entries, _sums
from tests.payments.test_ledger_stripe_db import _spost
from tests.payments.test_reversals_b_db import _alerts, _blocks, _gate, _monitor_ran, _reversal_monitor
from tests.payments.test_stripe_db import stripe  # noqa: F401 (the fixture sapp needs)
from tests.payments.test_stripe_reversals_db import paid, ref, refund, reversal, sapp, send  # noqa: F401 (fixtures)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]


def _credit_events(did: str) -> int:
    with fixture_db() as conn:
        return conn.execute("SELECT count(*) FROM public.donation_credit_events WHERE donation_id = %s",
                            (did,)).fetchone()[0]


def _stripe_blocks(did: str) -> list[str]:
    return [reason for reason, *_ in _blocks(did)]


def test_a_stripe_refund_is_blocked_while_pending_and_reversed_in_the_ledger_once_it_succeeds(sapp):  # noqa: F811
    did, pi, _ = paid(sapp, "authtest-w4b-w7")
    assert _spost(did) == "recognized"
    posted = len(_entries(did))
    assert _stripe_blocks(did) == []

    # a pending refund: 0084 blocks the payout; 0083 has nothing to reverse yet
    rid = ref()
    send(sapp, "refund.updated", refund(pi, rid, "pending", amount=2500))
    assert _stripe_blocks(did) == ["refund_pending"]
    assert _spost(did) == "unchanged" and len(_entries(did)) == posted
    assert reversal(did)[0] == 0

    # the reversal monitor, the gate and the block rows read this state; none of them writes a ledger entry or a
    # credit event, however often they run
    _monitor_ran()
    credit = _credit_events(did)
    for _ in range(2):
        _reversal_monitor()
        _gate()
        _stripe_blocks(did)
    assert len(_entries(did)) == posted and _credit_events(did) == credit

    # the same refund succeeds: PAY-15 applies 25.00, the block clears, the ledger reverses it exactly once
    send(sapp, "refund.updated", refund(pi, rid, "succeeded", amount=2500))
    assert reversal(did)[0] == 2500
    assert _stripe_blocks(did) == []
    assert _spost(did) == "reversed" and _spost(did) == "unchanged"
    s = _sums(did)
    assert s[("component_reversal", "gross")] == (2500, 2500)
    after_reversal, credit = len(_entries(did)), _credit_events(did)
    assert after_reversal > posted

    # 0084's alerts on that refund: once per key however often the monitor runs, and not a second reversal
    for _ in range(2):
        _reversal_monitor()
    assert len(_alerts("payment_refund_succeeded", payment_id=rid)) <= 1
    assert len(_entries(did)) == after_reversal and _credit_events(did) == credit
    assert _spost(did) == "unchanged"  # the poster after the monitor: still nothing new
    report = _check()
    assert report["ok"], report


def test_the_stripe_gate_stays_closed_for_the_reconciler_while_shadow_postings_carry_on(sapp):  # noqa: F811
    """The Stripe gate is not ok until the Stripe monitor and its reconciler have run (monitor_stale since 0088; no_reconciler before it); 0083's postings do not consult it
    (they are shadow, P-8), and a closed gate changes no posting. The Razorpay row is unaffected by either."""
    did, pi, _ = paid(sapp, "authtest-w4b-w7-gate")
    _monitor_ran()
    _reversal_monitor()
    gate = _gate()
    assert gate["stripe"][0] is False and gate["stripe"][1] == ["monitor_stale"]
    assert _spost(did) == "recognized"
    send(sapp, "refund.updated", refund(pi, ref(), "succeeded", amount=10000))  # a full refund
    assert _spost(did) == "reversed"
    s = _sums(did)
    for kind, comp in (("gross_recognized", "gross"), ("creator_entitlement", "creator"),
                       ("platform_allocation", "platform"), ("tds_withheld", "tds")):
        assert s[("component_reversal", comp)] == s[(kind, comp)]
    assert _gate()["stripe"][1] == gate["stripe"][1]  # the posting moved nothing in the gate
    with db("hyperchat_readonly") as conn:  # and a fully refunded, ledger-reversed donation is no payout risk
        assert conn.execute("SELECT count(*) FROM public.payment_payout_block_rows() WHERE donation_id = %s",
                            (did,)).fetchone()[0] == 0
    report = _check()
    assert report["ok"], report
