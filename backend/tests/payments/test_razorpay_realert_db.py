"""0157 on PostgreSQL: a Razorpay finding is alerted once each time it stands, also when it ended between two runs
(0153's rule for Stripe), and the Razorpay run leaves what Stripe was told alone. Synthetic data."""

import time

from tests.integration import db, requires_db
from tests.payments.test_payments_db import client, rz_env  # noqa: F401 (fixtures)
from tests.payments.test_stripe_db import stripe  # noqa: F401 (the fixture sapp needs)
from tests.payments.test_stripe_reversals_db import paid as stripe_paid
from tests.payments.test_stripe_reversals_db import ref, refund, sapp, send  # noqa: F401 (fixture)
from tests.payments.test_w8_stripe_monitor_db import FakeStripe, _alerts, _refund_obj, _run, w8_clean  # noqa: F401
from tests.payments.test_webhook_lock_recovery_db import PAID, paid, razorpay_only, redeliver  # noqa: F401 (fixtures)

pytestmark = [requires_db, __import__("pytest").mark.usefixtures("accounting_active", "w8_clean")]
KIND = "stripe_reconciliation_unmatched"  # both providers' findings carry it


def told() -> int:
    return len(_alerts(KIND))


def test_a_finding_that_ends_and_stands_again_is_alerted_again_once(razorpay_only):  # noqa: F811
    p = razorpay_only
    o, did = paid(p), p.ref("dispute")

    def listed(deducted: int) -> int:
        p.monitor(o, disputes=[(o, did, "lost")], deducted=deducted)
        return told()

    assert [listed(0), listed(0), listed(0)] == [0, 1, 1]
    redeliver(p, p.dispute(o, did, deducted=0), "integrity_recorded")  # it agrees: the finding ends
    assert listed(0) == 1
    assert listed(PAID) == 2  # the debit is taken: the signed state lacks it, the finding stands again
    assert listed(PAID) == 2
    first, again = (a[1] for a in _alerts(KIND))
    assert first == again  # the same finding, the same text


def test_a_finding_that_ended_between_two_runs_and_stands_again_is_alerted_again(razorpay_only):  # noqa: F811
    p = razorpay_only
    o, did = paid(p), p.ref("dispute")

    def listed() -> int:
        p.monitor(o, disputes=[(o, did, "lost")])
        return told()

    assert [listed(), listed()] == [0, 1]
    redeliver(p, p.dispute(o, did), "integrity_recorded")  # it agrees: ended
    redeliver(p, p.dispute(o, did, status="won"), "integrity_recorded")  # two outcomes: it stands again, no run between
    assert [listed(), listed()] == [2, 2]


def test_the_razorpay_run_leaves_what_stripe_was_told_alone(sapp):  # noqa: F811
    _, pi, _ = stripe_paid(sapp, "authtest-realert-stripe")
    api, rid, at = FakeStripe(), ref(), int(time.time()) - 3600

    def listed() -> int:
        api.refunds = [_refund_obj(pi, rid, at, status="failed")]
        _run(api)
        return told()

    assert [listed(), listed()] == [0, 1]
    time.sleep(1.1)  # the signed event is of a later second than the listing
    send(sapp, "refund.updated", refund(pi, rid, "succeeded"))
    with db("hyperchat_paymonitor") as conn:
        conn.execute("SELECT public.payment_razorpay_reconciler_record('[]', now() - interval '1 hour', now(), NULL)")
    assert listed() == 1
