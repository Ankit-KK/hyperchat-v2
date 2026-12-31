"""Q92-G5 (0157) on PostgreSQL: who may record a lost refund or dispute, what refuses it, how the record and signed
events order, and the mark that keeps payouts closed after a restore. Real routes, passkey grants, clients (over a fake
transport) and definers; synthetic data. The full recovery of both providers and both kinds: test_webhook_lock_recovery_db."""

import time

import psycopg
import pytest
from psycopg.types.json import Jsonb

from tests.integration import db, fixture_db, requires_db, set_accounting
from tests.payments.fakes import integrity_body
from tests.payments import payout_blocks_before as old
from tests.payments.lost_reversals_tools import PAYER, REASON, URL
from tests.payments.test_accounting_db import _settle, _state
from tests.payments.test_activation_db import _keep, _run
from tests.payments.test_payout_batches_db import _admin_session, policy  # noqa: F401 (policy: fixture)
from tests.payments.test_payments_db import client, rz_env  # noqa: F401 (fixtures)
from tests.payments.test_stripe_db import stripe  # noqa: F401 (the fixture sapp needs)
from tests.payments.test_stripe_reversals_db import sapp  # noqa: F401 (fixture)
from tests.payments.test_w8_stripe_monitor_db import w8_clean  # noqa: F401 (fixture)
from tests.payments.test_webhook_lock_recovery_db import (  # noqa: F401 (fixtures)
    PAID,
    REFUND,
    in_ledger,
    owner,
    paid,
    post_twice,
    provider,
    razorpay_only,
    reasons,
    redeliver,
)
from tests.stepup.session_recheck import CASES, Op
from tests.stepup.test_mfa_api import consumed
from tests.stepup.test_sec_a_f_db import api  # noqa: F401 (fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("accounting_active", "w8_clean")]


def records(did: str) -> list:
    with fixture_db() as conn:
        return conn.execute("SELECT provider_ref, status, amount_paise, shown_at, actor_user_id::text, reason FROM "
                            "public.payment_owner_reversal_records WHERE donation_id = %s ORDER BY provider_ref",
                            (did,)).fetchall()


def lost(p, owner, status: str = "processed", monitored: str | None = "processed", **over):  # noqa: F811
    """A paid donation, one refund the provider shows as `status` and the monitor listed as `monitored` (None: not yet),
    and the owner: (order, the refund's id, owner)."""
    o, ref = paid(p), p.ref("refund")
    if monitored:
        p.monitor(o, refunds=[(o, ref, monitored)])
    me = owner(p)
    me.provider.objects = p.objects(o, refunds=[(o, ref, status)], **over)
    return o, ref, me


def nothing_changed(o, grant: str | None) -> None:
    assert records(o.did) == [] and in_ledger(o) == PAID
    assert grant is None or not consumed(grant)


# ── who ────────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_only_the_recorded_owner_with_a_passkey_grant_for_exactly_this_evidence_records_it(razorpay_only, owner):  # noqa: F811
    o, ref, me = lost(razorpay_only, owner)
    seen = me.review(o.did)
    assert seen.status_code == 200 and PAYER not in seen.text
    seen = seen.json()
    assert [(i["provider_ref"], i["standing"]) for i in seen["evidence"]["items"]] == [(ref, "to_record")]
    assert seen["ledger"] == {"reversed_now": 0, "hold_now": None, "reversed_after": REFUND, "hold_after": None}
    r = me.post(o.did, seen, None)  # step-up is in draft: still refused without a grant
    assert (r.status_code, r.json()["reason"]) == (403, "step_up_required")
    other = _admin_session(me.api, "authtest-lost-other")
    grant = me.approve(o.did, seen, by=other[:3])
    r = me.post(o.did, seen, grant, by=other[:3])
    assert (r.status_code, r.json()["code"]) == (403, "not_owner")
    nothing_changed(o, grant)
    grant = me.approve(o.did, seen)
    assert me.post(o.did, seen, grant, reason=REASON + " and more").status_code == 403  # not what was approved
    nothing_changed(o, grant)
    assert me.post(o.did, seen, grant).status_code == 200 and consumed(grant)
    [(got, status, amount, _, actor, reason)] = records(o.did)
    assert (got, status, amount, actor, reason) == (ref, "processed", REFUND, me.uid, REASON)
    post_twice(razorpay_only, o)
    assert in_ledger(o) == PAID - REFUND and reasons(o) == []
    r = me.record(o.did)  # again: nothing left to record
    assert (r.status_code, r.json()["code"]) == (409, "nothing_to_record")
    shown = me.b.get("/api/v1/admin/audit", params={"action": "reversal_recorded", "subject_id": o.did}).json()
    assert [(e["actor_id"], e["has_note"]) for e in shown["events"]] == [(me.uid, True)]


def test_an_account_without_the_administrator_role_reads_and_records_nothing(razorpay_only, owner):  # noqa: F811
    o, _, me = lost(razorpay_only, owner)
    from tests.integration import new_browser
    stranger = new_browser(me.api)
    assert stranger.get(f"{URL}/{o.did}").status_code == 401
    assert stranger.post(f"{URL}/{o.did}", json={"digest": "0" * 64, "reason": REASON}).status_code in (401, 403)
    assert me.provider.sent == []


def test_no_runtime_role_writes_a_record_or_a_mark_and_nobody_changes_one(razorpay_only, owner):  # noqa: F811
    o, _, me = lost(razorpay_only, owner)
    assert me.record(o.did).status_code == 200
    call = "SELECT * FROM public.payment_owner_reversal_record(%s, '{}', now(), '', '')"
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_paymonitor", "hyperchat_readonly"):
        for sql in ("INSERT INTO public.payment_full_check_marks (reason) VALUES ('a runtime role')",
                    "UPDATE public.payment_owner_reversal_records SET reason = 'x'",
                    "DELETE FROM public.payment_owner_reversal_records", "SELECT * FROM public.payment_evidence_rows"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), db(role) as conn:
                conn.execute("SET default_transaction_read_only = off")  # readonly's default would refuse first
                conn.execute(sql)
        if role != "hyperchat_app":
            with pytest.raises(psycopg.errors.InsufficientPrivilege), db(role) as conn:
                conn.execute(call, (o.did,))
    with fixture_db() as conn:
        for sql in ("UPDATE public.payment_owner_reversal_records SET reason = reason",
                    "DELETE FROM public.payment_owner_reversal_records"):
            with pytest.raises(psycopg.Error), conn.transaction():
                conn.execute(sql)


# ── the approval's own session, checked again right before the write (owner 2026-12-23) ──────────────────────────────

ONCE = "used once only"


def approved(p, owner) -> Op:  # noqa: F811
    """One lost refund the owner has approved, not recorded yet; the definer itself, called as the route calls it."""
    o, _, me = lost(p, owner)
    seen = me.review(o.did).json()
    return Op(me.approve(o.did, seen), lambda conn: conn.execute(
        "SELECT o_result FROM public.payment_owner_reversal_record(%s, %s, date_trunc('second', now()), %s, %s)",
        (o.did, Jsonb(seen["evidence"]), seen["digest"], REASON)).fetchone()[0], lambda: len(records(o.did)), "recorded",
        "step_up_required", disabled="owner_inactive",  # asked first: the owner's account is no active administrator
        lock=f"1 FROM public.donations WHERE id = '{o.did}' FOR UPDATE")


@pytest.mark.parametrize("case", [c for c in CASES if c != ONCE])  # that one: below
def test_the_session_of_the_approval_is_checked_again_right_before_the_record(razorpay_only, owner, case):  # noqa: F811
    CASES[case](approved(razorpay_only, owner))


def test_an_approval_records_once(razorpay_only, owner):  # noqa: F811
    op = approved(razorpay_only, owner)
    with db() as conn:
        with conn.transaction():
            assert op.consume(conn) == "ok" and op.call(conn) == op.done
            with pytest.raises(psycopg.Error, match="needs its own"), conn.transaction():
                op.call(conn)
        with conn.transaction():
            assert op.consume(conn) == "consumed" and op.call(conn) == op.again
    assert op.written() == 1 and op.spent()


# ── what refuses it ────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("status, monitored, over, code", [
    ("processed", None, {}, "finding_missing"),  # the monitor has not listed it: one source is not enough
    ("processed", "pending", {}, "finding_differs"),
    ("processed", "processed", {"refunded": REFUND + 1}, "refund_total"),
    ("processed", "processed", {"amount": 20000}, "payment_mismatch"),
    ("a_new_word", "a_new_word", {"refunded": 0}, "not_understood"),
])
def test_two_sources_that_do_not_agree_record_nothing(razorpay_only, owner, status, monitored, over, code):  # noqa: F811
    if "amount" in over:  # the payment itself, not the refund
        o, ref, me = lost(razorpay_only, owner)
        payment = me.provider.objects[f"/payments/{o.pid}"]
        me.provider.objects[f"/payments/{o.pid}"] = {**payment, "amount": over["amount"]}
    else:
        o, ref, me = lost(razorpay_only, owner, status, monitored, **over)
    seen = me.review(o.did).json()
    grant = me.approve(o.did, seen)
    r = me.post(o.did, seen, grant)
    assert (r.status_code, r.json()["code"]) == (409, code), r.text
    nothing_changed(o, grant)
    assert monitored is None or reasons(o) == ["reconciler_unmatched"]


def test_an_answer_that_changed_after_the_review_is_refused(provider, owner):  # noqa: F811
    p = provider
    o, ref = paid(p), p.ref("refund")
    p.monitor(o, refunds=[(o, ref, "succeeded")])
    me = owner(p)
    me.provider.objects = p.objects(o, refunds=[(o, ref, "succeeded")])
    seen = me.review(o.did).json()
    grant = me.approve(o.did, seen)
    me.provider.objects = p.objects(o, refunds=[(o, ref, "failed")])
    r = me.post(o.did, seen, grant)
    assert (r.status_code, r.json()["code"]) == (409, "evidence_changed")
    nothing_changed(o, grant)


def test_all_lost_refunds_of_a_payment_are_recorded_together_or_not_at_all(provider, owner):  # noqa: F811
    p = provider
    o, first, second = paid(p), p.ref("refund"), p.ref("refund")
    both = [(o, first, "succeeded"), (o, second, "succeeded")]
    p.monitor(o, refunds=both[:1])
    me = owner(p)
    me.provider.objects = p.objects(o, refunds=both)
    r = me.record(o.did)  # the monitor has not listed the second yet
    assert (r.status_code, r.json()["code"]) == (409, "finding_missing")
    nothing_changed(o, None)
    p.monitor(o, refunds=both)
    assert me.record(o.did).json()["recorded"] == 2
    post_twice(p, o)
    assert in_ledger(o) == PAID - 2 * REFUND and "reconciler_unmatched" not in reasons(o)


# ── evidence is of one payment and its donation ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("listed_first", [True, False])
def test_a_refund_event_of_no_donation_is_a_finding_and_can_be_recorded(
        razorpay_only, owner, listed_first):  # noqa: F811
    """Evidence agrees with a listing only when it is of that payment and its donation."""
    p = razorpay_only
    o, ref = p.order(), p.ref("refund")
    redeliver(p, p._event(integrity_body("refund.processed", ref=ref, payment_id=o.pid, order_id=None, amount=REFUND,
                                         created_at=p.at(), payment={"amount": PAID, "amount_refunded": REFUND})),
              "integrity_unknown_payment")
    if listed_first:  # the payment is not known yet: a finding, but nothing to alert or to block
        p.monitor(o, refunds=[(o, ref, "processed")])
    redeliver(p, p.capture(o), "completed")
    post_twice(p, o)
    if not listed_first:
        p.monitor(o, refunds=[(o, ref, "processed")])
    assert reasons(o) == ["reconciler_unmatched"] and in_ledger(o) == PAID
    me = owner(p)
    me.provider.objects = p.objects(o, refunds=[(o, ref, "processed")])
    assert [i["standing"] for i in me.review(o.did).json()["evidence"]["items"]] == ["to_record"]
    assert me.record(o.did).json()["recorded"] == 1
    post_twice(p, o)
    assert in_ledger(o) == PAID - REFUND and reasons(o) == []


# ── a reference that no signed message ever named ─────────────────────────────────────────────────────────────

def _fp(conn, did: str) -> str:
    return conn.execute("SELECT public.payment_evidence_fp(%s)", (did,)).fetchone()[0]


@pytest.mark.parametrize("accounting", ["active", "frozen"])
def test_a_reference_that_only_the_owners_record_names_changes_the_fingerprint(
        razorpay_only, owner, accounting):  # noqa: F811
    o, _ref, me = lost(razorpay_only, owner)
    _settle(o.did)
    with fixture_db() as conn:
        before = _fp(conn, o.did)
    set_accounting(accounting)
    assert me.record(o.did).json()["recorded"] == 1
    migration = old._load("0150_ledger_creator_reserves.py")
    with fixture_db() as conn:
        after = _fp(conn, o.did)
        assert after != before
        with conn.transaction(force_rollback=True):
            conn.execute(migration._FP_OLD)  # reads the whole current view by donation: nothing can be left out
            assert _fp(conn, o.did) == after
    if accounting == "frozen":  # nothing may be evaluated now: the donation waits, and no payout goes past it
        assert reasons(o) == ["evaluation_pending"]
    else:
        _settle(o.did)
        assert reasons(o) == []


def test_a_kept_hold_returns_when_the_owner_records_a_further_lost_dispute(razorpay_only, owner):  # noqa: F811
    """An operator's keep stands for exactly the evidence seen; a reversal only the owner can report is new evidence."""
    p = razorpay_only
    o, first, second = paid(p), p.ref("dispute"), p.ref("dispute")
    set_accounting("active", "hold")
    redeliver(p, p.dispute(o, first, deducted=REFUND), "integrity_recorded")
    _settle(o.did)
    assert _state(o.did)[:2] == (0, "H-DISPUTE-MODE")
    assert _keep(o.did, _run("resolve-keep", o.did)) == "kept"
    assert _settle(o.did) == "acknowledged" and _state(o.did)[:2] == (0, None)
    both = [(o, first, "lost"), (o, second, "lost")]
    p.monitor(o, disputes=both, deducted=REFUND)
    me = owner(p)
    me.provider.objects = p.objects(o, disputes=both, deducted=REFUND)
    r = me.record(o.did)
    assert r.status_code == 200, r.text
    assert (r.json()["recorded"], r.json()["accounting"]) == (1, "hold")
    assert _state(o.did)[:2] == (0, "H-DISPUTE-MODE") and "accounting_hold" in reasons(o)


# ── the record and signed events ───────────────────────────────────────────────────────────────────────────────────

def test_a_newer_event_replaces_the_record_and_one_of_the_same_second_holds_the_donation(razorpay_only, owner):  # noqa: F811
    p = razorpay_only
    o, ref, me = lost(p, owner)
    assert me.record(o.did).status_code == 200
    shown = int(records(o.did)[0][3].timestamp())
    post_twice(p, o)
    assert in_ledger(o) == PAID - REFUND
    p.at = lambda: shown - 1
    redeliver(p, p.refund(o, ref, status="pending"), "integrity_recorded")  # older: says nothing about the reading
    assert reasons(o) == []
    p.at = lambda: shown
    redeliver(p, p.refund(o, ref, status="failed"), "integrity_recorded")  # the same second: no order can be proven
    assert "accounting_hold" in reasons(o)
    post_twice(p, o)
    assert in_ledger(o) == PAID - REFUND
    p.at = lambda: shown + 1
    redeliver(p, p.refund(o, ref, status="failed"), "integrity_recorded")  # newer: the refund failed after all
    p.monitor(o, refunds=[(o, ref, "failed")])
    assert "accounting_hold" not in reasons(o) and "reconciler_unmatched" not in reasons(o)
    with fixture_db() as conn:
        assert conn.execute("SELECT status, conflicting FROM public.payment_integrity_current WHERE provider_ref = %s",
                            (ref,)).fetchall() == [("failed", False)]
        assert conn.execute("SELECT applied_reversed_paise, hold FROM public.donation_reversals WHERE donation_id = %s",
                            (o.did,)).fetchone() == (0, None)


def test_the_owner_can_record_again_when_the_provider_shows_a_new_state(razorpay_only, owner):  # noqa: F811
    p = razorpay_only
    o, ref, me = lost(p, owner)
    assert me.record(o.did).status_code == 200
    time.sleep(1.1)  # the next reading is of a later second
    p.monitor(o, refunds=[(o, ref, "failed")])
    assert "reconciler_unmatched" in reasons(o)
    me.provider.objects = p.objects(o, refunds=[(o, ref, "failed")])
    assert me.record(o.did).json()["recorded"] == 1
    assert "reconciler_unmatched" not in reasons(o)
    with fixture_db() as conn:
        assert conn.execute("SELECT applied_reversed_paise, hold FROM public.donation_reversals WHERE donation_id = %s",
                            (o.did,)).fetchone() == (0, None)


# ── after a restore ────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_full_check_mark_closes_both_gates_until_everything_was_listed_again(provider):  # noqa: F811
    p = provider
    o = paid(p)

    def gap() -> bool:
        with db("hyperchat_readonly") as conn:
            return "reconciler_gap" in conn.execute(
                "SELECT reasons FROM public.payment_payout_gate() WHERE provider = %s", (p.name,)).fetchone()[0]

    def monitored() -> int:
        """Runs until the listing has caught up (at most a day of history each)."""
        for runs in range(1, 12):
            p.monitor(o)
            if not gap():
                return runs
        raise AssertionError("the gate never opened")
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET created_at = now() - interval '3 days' WHERE id = %s", (o.did,))
    try:
        assert monitored() > 1
        p.monitor(o)
        assert not gap()
        with fixture_db() as conn:
            conn.execute("INSERT INTO public.payment_full_check_marks (reason) VALUES ('test: restored from a backup')")
        assert gap()
        p.monitor(o)
        assert gap()  # one day of three
        assert monitored() > 1
    finally:
        with fixture_db() as conn:
            conn.execute("UPDATE public.donations SET created_at = now() WHERE id = %s", (o.did,))
