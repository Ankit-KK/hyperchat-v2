"""9159 on PostgreSQL: the two ways a "closed" dispute that nobody could decide becomes clear again: the owner's record of
what Razorpay shows (also without a finding), and the monitor's daily read of a dispute too old to be listed. Neither
frees anything: two people are still needed. Real routes, monitor and definers over fake transports; synthetic data."""

import secrets
import time

import pytest

from tests.integration import fixture_db, requires_db
from tests.payments import test_payments_db as rz
from tests.payments.fakes import integrity_body
from tests.payments.test_accounting_db import _settle, _state
from tests.payments.test_payments_db import client, rz_env  # noqa: F401 (fixtures)
from tests.payments.test_payout_batches_db import policy  # noqa: F401 (fixture)
from tests.payments.test_second_person_db import (  # noqa: F401 (fixtures)
    LOST,
    UNCONFIRMED,
    WON,
    confirmed,
    outside,
    people,
    report,
)
from tests.payments.test_w8_stripe_monitor_db import w8_clean  # noqa: F401 (fixture)
from tests.payments.test_webhook_lock_recovery_db import (  # noqa: F401 (fixtures)
    PAID,
    owner,
    paid,
    razorpay_only,
    reasons,
    redeliver,
)
from tests.stepup.test_sec_a_f_db import api  # noqa: F401 (fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("accounting_active", "w8_clean")]


def says(p, o, ref: str, status: str, at: int | None, deducted: int = 0) -> None:
    """One signed message about the dispute, made by Razorpay at `at` (None: it names no time)."""
    event = {"open": "payment.dispute.created"}.get(status, f"payment.dispute.{status}")
    redeliver(p, ("authtest-a80-" + secrets.token_hex(8), integrity_body(
        event, ref=ref, payment_id=o.pid, order_id=o.session, amount=PAID, created_at=at, amount_deducted=deducted)),
        "integrity_recorded")


def disputed(p, *messages):
    """A paid donation, and the messages (status, seconds ago or None) about its one dispute."""
    o, ref, now = paid(p), p.ref("dispute"), int(time.time())
    for status, ago in messages:
        says(p, o, ref, status, None if ago is None else now - ago)
    return o, ref


def records(o) -> list:
    with fixture_db() as conn:
        return conn.execute("SELECT status, finding_id IS NULL FROM public.payment_owner_reversal_records "
                            "WHERE donation_id = %s ORDER BY recorded_at", (o.did,)).fetchall()


@pytest.mark.parametrize("messages, finding", [
    ([("closed", 600), ("closed", None)], False),  # one message without a time
    ([("closed", 600), ("open", 600)], False),  # two different ones in the same second
    ([("closed", 900), ("open", 600)], False),  # closed again at Razorpay, but that message never came
    ([], True),  # no message at all: the ordinary finding of 0157
])
def test_the_owners_record_makes_the_case_clear_and_frees_nothing(
        razorpay_only, owner, people, outside, messages, finding):  # noqa: F811
    p = razorpay_only
    o, ref = disputed(p, *messages)
    outside()
    if not finding:
        assert report(people[0], ref, WON)["result"] == "case_not_clear"
    p.monitor(o, disputes=[(o, ref, "closed")])
    assert ("reconciler_unmatched" in reasons(o)) is finding
    me = owner(p)
    me.provider.objects = p.objects(o, disputes=[(o, ref, "closed")])
    seen = me.review(o.did).json()
    assert [i["standing"] for i in seen["evidence"]["items"]] == ["to_record"]
    r = me.post(o.did, seen, me.approve(o.did, seen))
    assert r.status_code == 200 and r.json()["recorded"] == 1, r.text
    assert records(o) == [("closed", not finding)]
    _settle(o.did)
    assert reasons(o) == [UNCONFIRMED]
    confirmed(people, ref, WON)
    _settle(o.did)
    assert reasons(o) == [] and _state(o.did)[0] == 0


def test_a_record_without_a_finding_needs_a_newer_listing_of_exactly_this_closed(razorpay_only, owner):  # noqa: F811
    p = razorpay_only
    o, ref = disputed(p, ("closed", 600), ("closed", None))
    me = owner(p)
    me.provider.objects = p.objects(o, disputes=[(o, ref, "closed")])

    def refused() -> str:
        seen = me.review(o.did).json()
        r = me.post(o.did, seen, me.approve(o.did, seen))
        assert r.status_code == 409 and records(o) == [], r.text
        return r.json()["code"]
    assert refused() == "finding_missing"  # not listed yet: one source is not enough
    p.monitor(o, disputes=[(o, ref, "closed")])
    shown = me.provider.objects[f"/disputes/{ref}"]
    me.provider.objects[f"/disputes/{ref}"] = {**shown, "phase": "pre_arbitration"}
    assert refused() == "finding_differs"
    me.provider.objects[f"/disputes/{ref}"] = shown
    says(p, o, ref, "open", int(time.time()) + 60)  # a message newer than the listing
    assert refused() == "finding_missing"


def test_a_message_without_a_time_that_says_something_else_stays_held(razorpay_only, owner, people):  # noqa: F811
    """No way out, on purpose: nobody can prove what came last (the owner decides, open)."""
    p = razorpay_only
    o, ref = disputed(p, ("closed", 600), ("open", None))
    _settle(o.did)
    assert UNCONFIRMED in reasons(o)
    p.monitor(o, disputes=[(o, ref, "closed")])
    me = owner(p)
    me.provider.objects = p.objects(o, disputes=[(o, ref, "closed")])
    me.record(o.did)
    _settle(o.did)
    assert UNCONFIRMED in reasons(o) and report(people[0], ref, WON)["result"] == "case_not_clear"


def test_the_same_lost_beside_closed_is_deducted_once_and_the_owners_record_ends_the_hold(
        razorpay_only, owner, people, outside):  # noqa: F811
    p = razorpay_only
    o, ref = disputed(p, ("closed", 600))
    outside()
    confirmed(people, ref, LOST, money=True)
    _settle(o.did)
    assert _state(o.did)[:2] == (PAID, None) and reasons(o) == []
    says(p, o, ref, "lost", int(time.time()) - 300, deducted=PAID)
    _settle(o.did)
    assert _state(o.did)[:2] == (PAID, "H-CONFLICT")
    p.monitor(o, disputes=[(o, ref, "lost")])
    me = owner(p)
    me.provider.objects = p.objects(o, disputes=[(o, ref, "lost")])
    r = me.record(o.did)
    assert r.status_code == 200 and r.json()["recorded"] == 1, r.text
    assert _state(o.did)[:2] == (PAID, None) and reasons(o) == []


# ── the monitor reads what it no longer lists ──────────────────────────────────────────────────────────────────────

def dispute(o, ref: str, status: str, deducted: int = 0) -> dict:
    return {"id": ref, "payment_id": o.pid, "status": status, "phase": "chargeback", "amount": PAID, "currency": "INR",
            "amount_deducted": deducted}


def test_a_waiting_dispute_too_old_to_be_listed_is_read_by_its_id(razorpay_only):  # noqa: F811
    p = razorpay_only
    o, ref = disputed(p, ("closed", 600))
    _settle(o.did)
    old = {"disputes": [(o, ref, "closed")], "created": 200 * 86400}
    p.monitor(o, **old, by_id={ref: dispute(o, ref, "closed")})
    assert ("dispute", ref) in p.calls and reasons(o) == [UNCONFIRMED]
    p.monitor(o, **old, by_id={ref: dispute(o, ref, "closed")})
    assert ("dispute", ref) not in p.calls  # once a day
    with fixture_db() as conn:
        conn.execute("UPDATE public.razorpay_reconciler_runs SET finished_at = finished_at - interval '25 hours' "
                     "WHERE again")
    p.monitor(o, **old, by_id={ref: dispute(o, ref, "lost", PAID)})
    assert "reconciler_unmatched" in reasons(o)  # Razorpay says something no message of ours says


def test_a_read_that_fails_leaves_this_donation_blocked_and_the_listing_complete(razorpay_only):  # noqa: F811
    p = razorpay_only
    o, ref = disputed(p, ("closed", 600))
    _settle(o.did)
    summary = p.monitor(o)
    assert ("dispute", ref) in p.calls and summary["reconciler_error"] is None and summary["listed_again"] == 0
    assert reasons(o) == [UNCONFIRMED]
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.razorpay_reconciler_runs WHERE ok AND again").fetchone()[0] == 1


def test_a_dispute_with_an_outcome_is_not_read(razorpay_only, people, outside):  # noqa: F811
    p = razorpay_only
    o, ref = disputed(p, ("closed", 600))
    outside()
    confirmed(people, ref, WON)
    p.monitor(o)
    assert ("dispute", ref) not in p.calls
    assert rz.donation(o.order_id)["id"] == o.did
