"""Stripe reversals stage A on PostgreSQL: signed refund / dispute events through the real sapp, receive definer and
PAY-15 (reversals plan 03; owner 2026-12-02, narrowed 2026-12-04).

Every event body is written from Stripe's documentation (UNCONFIRMED until the sandbox capture, OD-10; see
stripe_integrity_corpus). Accounting is active with dispute mode 'apply' (conftest.accounting_active), the mode in
which a Razorpay lost dispute WOULD be applied: a Stripe lost dispute must still never become an applied reversal."""

import secrets
import time
from decimal import Decimal

import psycopg
import pytest

from tests.integration import STRIPE_TEST_EVENT_PREFIX, db, fixture_db, requires_db, set_accounting
from tests.payments.stripe_integrity_corpus import dispute_object, raw, refund_object
from tests.payments.stripe_integrity_corpus import event as stripe_event
from tests.payments.test_activation_db import _run
from tests.payments.test_payments_db import totals
from tests.payments.test_stripe_db import event, header, new_order, post, state, stripe  # noqa: F401 (fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("accounting_active")]


@pytest.fixture
def sapp(stripe):  # noqa: F811
    stripe.app_state.payments.repo.accounting = True  # injected: the setting itself refuses to be enabled
    return stripe


def paid(sapp, slug: str, currency: str = "inr") -> tuple[str, str, str]:
    """A completed Stripe donation of 100.00: (donation id, PaymentIntent, creator id)."""
    out, session = new_order(sapp, slug)
    raw_ = event(session, out["order_id"], currency=currency)
    assert post(sapp, raw_, header(sapp.secret, raw_)).json() == {"status": "completed"}
    st = state(out["order_id"])
    with db() as conn:
        sid = conn.execute("SELECT streamer_id::text FROM public.donations WHERE id = %s", (st[6],)).fetchone()[0]
    return st[6], st[2], sid


def send(sapp, event_type: str, obj: dict, **over) -> dict:
    body = raw(stripe_event(event_type, obj, id=STRIPE_TEST_EVENT_PREFIX + secrets.token_hex(8),
                            created=int(time.time()), **over))
    r = post(sapp, body, header(sapp.secret, body))
    assert r.status_code == 200, r.text
    return r.json()


def refund(pi: str, ref: str, status: str, amount: int = 2500, currency: str = "inr") -> dict:
    return refund_object(id=ref, payment_intent=pi, status=status, amount=amount, currency=currency)


def dispute(pi: str, ref: str, status: str, amount: int = 10000, bt=None, currency: str = "inr") -> dict:
    return dispute_object(id=ref, payment_intent=pi, status=status, amount=amount, currency=currency,
                          balance_transactions=[{"amount": -amount}] if bt is None else bt)


def reversal(did: str) -> tuple:
    """(applied reversal, hold, flags, credited_inr)."""
    with db() as conn:
        rev = conn.execute("SELECT applied_reversed_paise, hold, flags FROM public.donation_reversals "
                           "WHERE donation_id = %s", (did,)).fetchone()
        credited = conn.execute("SELECT credited_inr FROM public.donations WHERE id = %s", (did,)).fetchone()[0]
    return (*(rev or (0, None, [])), credited)


def ref(prefix: str = "re_") -> str:
    return prefix + "TEST" + secrets.token_hex(6)


# ── refunds are accounted ─────────────────────────────────────────────────────────────────────────────────────────

def test_a_succeeded_refund_reverses_pro_rata_once_and_a_redelivery_adds_nothing(sapp):
    did, pi, sid = paid(sapp, "authtest-sr-ref")
    r1 = ref()
    assert send(sapp, "refund.created", refund(pi, r1, "pending")) == {"status": "integrity_recorded"}
    assert reversal(did) == (0, None, [], Decimal("100.00"))  # pending: money has not left
    obj = refund(pi, r1, "succeeded")
    body = raw(stripe_event("refund.updated", obj, id=STRIPE_TEST_EVENT_PREFIX + secrets.token_hex(8),
                            created=int(time.time())))
    assert post(sapp, body, header(sapp.secret, body)).json() == {"status": "integrity_recorded"}
    assert post(sapp, body, header(sapp.secret, body)).json() == {"status": "duplicate"}
    send(sapp, "refund.updated", obj)  # a second Event object for the same change (Stripe may send one)
    assert reversal(did) == (2500, None, [], Decimal("75.00")) and totals(sid) == [("Ravi", Decimal("75.00"), 1)]
    send(sapp, "refund.updated", refund(pi, ref(), "succeeded", amount=7500))  # a second partial refund
    assert reversal(did) == (10000, None, [], Decimal("0.00"))


def test_a_refund_that_fails_after_succeeding_is_restored_in_either_arrival_order(sapp):
    for order in (("succeeded", "failed"), ("failed", "succeeded")):
        did, pi, _ = paid(sapp, "authtest-sr-fail-" + order[0][:3])
        r1 = ref()
        send(sapp, "refund.updated", refund(pi, r1, order[0]))
        send(sapp, "refund.failed" if order[1] == "failed" else "refund.updated", refund(pi, r1, order[1]))
        assert reversal(did)[0] == 0 and reversal(did)[3] == Decimal("100.00"), order
    did, pi, _ = paid(sapp, "authtest-sr-cancel")
    r2 = ref()
    send(sapp, "refund.updated", refund(pi, r2, "canceled"))
    send(sapp, "refund.created", refund(pi, r2, "pending"))  # late, lower in the lattice: changes nothing
    assert reversal(did)[0] == 0


def test_a_refund_in_another_currency_or_an_unknown_status_is_held(sapp):
    did, pi, _ = paid(sapp, "authtest-sr-cur")
    send(sapp, "refund.updated", refund(pi, ref(), "succeeded", currency="usd"))
    assert reversal(did)[:2] == (0, "H-CURRENCY")
    did, pi, _ = paid(sapp, "authtest-sr-unk")
    r1 = ref()
    send(sapp, "refund.updated", refund(pi, r1, "succeeded"))
    assert reversal(did)[:2] == (2500, None)
    send(sapp, "refund.updated", refund(pi, r1, "reversed_somehow"))  # a status this code does not know
    assert reversal(did)[:2] == (2500, "H-CONFLICT")  # frozen at the applied value, never silently restored


# ── disputes are recorded and always held ─────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("mode", ["apply", "hold"])
def test_a_lost_stripe_dispute_never_becomes_an_applied_reversal_in_either_dispute_mode(sapp, mode):
    """Owner narrowing 2026-12-04 (coordinator condition 4): refunds-only for Stripe until OD-1 / OD-L5 / OD-11."""
    set_accounting("active", mode)
    did, pi, sid = paid(sapp, "authtest-sr-lost-" + mode)
    d1 = ref("du_")
    assert send(sapp, "charge.dispute.created", dispute(pi, d1, "needs_response")) == {"status": "integrity_recorded"}
    assert reversal(did) == (0, None, ["F-OPEN"], Decimal("100.00"))
    send(sapp, "charge.dispute.funds_withdrawn", dispute(pi, d1, "needs_response"))
    send(sapp, "charge.dispute.closed", dispute(pi, d1, "lost"))
    assert reversal(did) == (0, "H-DISPUTE-MODE", [], Decimal("100.00"))
    assert totals(sid) == [("Ravi", Decimal("100.00"), 1)]
    # the API role cannot apply it directly either: the core refuses a clear result for a Stripe lost dispute
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db("hyperchat_app") as conn:
        conn.execute("SELECT public.donation_accounting_apply(%s, 10000, NULL, '{}', %s)", (did, [d1]))
    assert reversal(did)[0] == 0


def test_a_lost_dispute_in_another_currency_and_a_refund_plus_a_loss_are_held(sapp):
    did, pi, _ = paid(sapp, "authtest-sr-usd")
    send(sapp, "charge.dispute.closed", dispute(pi, ref("du_"), "lost", currency="usd"))  # the cardholder's currency
    assert reversal(did)[:2] == (0, "H-CURRENCY")
    did, pi, _ = paid(sapp, "authtest-sr-both")
    send(sapp, "refund.updated", refund(pi, ref(), "succeeded"))
    assert reversal(did)[:2] == (2500, None)
    send(sapp, "charge.dispute.closed", dispute(pi, ref("du_"), "lost"))
    assert reversal(did)[:2] == (2500, "H-BOTH")  # OD-11 (a): the refund stays applied; the owner resolves the rest


def test_a_won_dispute_and_inquiries_move_nothing(sapp):
    did, pi, _ = paid(sapp, "authtest-sr-won")
    d1 = ref("du_")
    send(sapp, "charge.dispute.created", dispute(pi, d1, "warning_needs_response", bt=[]))
    assert reversal(did) == (0, None, ["F-OPEN"], Decimal("100.00"))
    send(sapp, "charge.dispute.closed", dispute(pi, d1, "warning_closed", bt=[]))
    assert reversal(did)[:3] == (0, None, [])
    d2 = ref("du_")
    send(sapp, "charge.dispute.created", dispute(pi, d2, "needs_response"))
    send(sapp, "charge.dispute.closed", dispute(pi, d2, "won", bt=[{"amount": -10000}, {"amount": 10000}]))
    assert reversal(did)[:3] == (0, None, [])



def test_a_lost_dispute_that_stripe_later_turns_into_a_win_stays_held_and_moves_nothing(sapp):
    """Stripe documents that a dispute's status can, in rare cases, change from lost to won (disputes/how-disputes-work,
    read 2026-12-04). Both are terminal, so the top-ranked snapshots disagree: conflicting, held and frozen at 0 for
    the owner's resolution, never a reversal and never a silent release."""
    did, pi, sid = paid(sapp, "authtest-sr-flip")
    d1 = ref("du_")
    send(sapp, "charge.dispute.closed", dispute(pi, d1, "lost"))
    assert reversal(did) == (0, "H-DISPUTE-MODE", [], Decimal("100.00"))
    send(sapp, "charge.dispute.closed", dispute(pi, d1, "won", bt=[{"amount": -10000}, {"amount": 10000}]))
    assert reversal(did)[:2] == (0, "H-CONFLICT") and reversal(did)[3] == Decimal("100.00")
    assert totals(sid) == [("Ravi", Decimal("100.00"), 1)]

# ── out of order: evidence ahead of its completion, and uncredited captures ───────────────────────────────────────

def test_a_refund_ahead_of_its_completion_is_kept_and_adopted_when_the_completion_commits(sapp):
    out, session = new_order(sapp, "authtest-sr-early")
    pi = "pi_" + "TEST" + secrets.token_hex(8)
    r1 = ref()
    assert send(sapp, "refund.updated", refund(pi, r1, "succeeded")) == {"status": "integrity_pending"}
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.payment_integrity_pending WHERE provider_payment_id = %s",
                            (pi,)).fetchone() == (1,)
        assert conn.execute("SELECT count(*) FROM public.payment_integrity_events WHERE provider_payment_id = %s",
                            (pi,)).fetchone() == (0,)
    raw_ = event(session, out["order_id"], intent=pi)
    assert post(sapp, raw_, header(sapp.secret, raw_)).json() == {"status": "completed"}
    did = state(out["order_id"])[6]
    with fixture_db() as conn:
        assert conn.execute("SELECT match_type, consistent, provider FROM public.payment_integrity_events "
                            "WHERE provider_payment_id = %s", (pi,)).fetchall() == [("payment", True, "stripe")]
    assert reversal(did)[:2] == (2500, None)
    # a redelivery of the early refund is a duplicate (its webhook event is recorded), never a second adoption
    send(sapp, "refund.updated", refund(pi, r1, "succeeded"))
    assert reversal(did)[:2] == (2500, None)


def test_a_refund_of_an_uncredited_capture_is_recorded_against_no_donation(sapp):
    out, session = new_order(sapp, "authtest-sr-unc")
    raw_ = event(session, out["order_id"], amount_total=999)  # an amount mismatch: captured, never credited
    assert post(sapp, raw_, header(sapp.secret, raw_)).json() == {"status": "amount_mismatch"}
    with fixture_db() as conn:
        pi = conn.execute("SELECT context->>'payment_id' FROM public.system_alerts WHERE "
                          "context->>'kind' = 'captured_without_donation' AND context->>'order_id' = %s",
                          (session,)).fetchone()[0]
    assert send(sapp, "refund.updated", refund(pi, ref(), "succeeded", amount=999)) == \
        {"status": "integrity_unknown_payment"}
    with fixture_db() as conn:
        assert conn.execute("SELECT match_type, donation_id FROM public.payment_integrity_events "
                            "WHERE provider_payment_id = %s", (pi,)).fetchall() == [("none", None)]
    assert state(out["order_id"])[0] == "pending"


# ── signing and binding ───────────────────────────────────────────────────────────────────────────────────────────

def test_a_live_mode_or_connect_event_records_no_evidence(sapp):
    did, pi, _ = paid(sapp, "authtest-sr-mode")
    assert send(sapp, "refund.updated", refund(pi, ref(), "succeeded"), livemode=True) == {"status": "account_mismatch"}
    assert send(sapp, "refund.updated", refund(pi, ref(), "succeeded"), account="acct_TEST1") == \
        {"status": "account_mismatch"}
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.payment_integrity_events WHERE provider_payment_id = %s",
                            (pi,)).fetchone() == (0,)
    assert reversal(did)[0] == 0


def test_a_forged_refund_writes_nothing(sapp):
    did, pi, _ = paid(sapp, "authtest-sr-forge")
    body = raw(stripe_event("refund.updated", refund(pi, ref(), "succeeded"),
                            id=STRIPE_TEST_EVENT_PREFIX + secrets.token_hex(8), created=int(time.time())))
    r = post(sapp, body, header("wh" + "sec_" + "TESTONLY" + secrets.token_hex(16), body))
    assert r.status_code == 401
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.payment_integrity_events WHERE provider_payment_id = %s",
                            (pi,)).fetchone() == (0,)
    assert reversal(did)[0] == 0


def test_runtime_roles_cannot_write_stripe_evidence_or_pending_rows(sapp):
    did, pi, _ = paid(sapp, "authtest-sr-rights")
    for role in ("hyperchat_app", "hyperchat_worker"):
        for table in ("payment_integrity_events", "payment_integrity_pending"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), db(role) as conn:
                conn.execute(f"INSERT INTO public.{table} (webhook_event_id) SELECT id FROM public.payment_webhook_events "
                             "LIMIT 1")
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db(role) as conn:
            conn.execute("SELECT public.stripe_integrity_parse('{}'::bytea)")


# ── W4 B (migration 0084): Stripe rows through the payout blocks and the reversal monitor ───────────────────────────

def test_w4b_a_stripe_dispute_blocks_its_donation_and_is_alerted_with_its_provider(sapp):
    did, pi, _ = paid(sapp, "authtest-sr-w4b")
    d1 = ref("du_")
    send(sapp, "charge.dispute.created", dispute(pi, d1, "needs_response"))
    with db("hyperchat_readonly") as conn:
        assert conn.execute("SELECT reason, amount_at_risk_paise, provider FROM public.payment_payout_blocks "
                            "WHERE donation_id = %s", (did,)).fetchall() == [("chargeback_open", 10000, "stripe")]
    send(sapp, "charge.dispute.funds_withdrawn", dispute(pi, d1, "needs_response"))
    with db("hyperchat_paymonitor") as conn:
        conn.execute("SELECT public.payment_reversal_monitor(500000)")
    with fixture_db() as conn:
        rows = conn.execute("SELECT context ->> 'kind', severity, context ->> 'provider' FROM public.system_alerts "
                            "WHERE source = 'payments_reversals' AND context ->> 'provider_ref' = %s ORDER BY 1",
                            (d1,)).fetchall()
    assert rows == [("payment_dispute_funds_withdrawn", "critical", "stripe"),
                    ("payment_dispute_opened", "critical", "stripe")]
    r1 = ref()
    send(sapp, "refund.updated", refund(pi, r1, "succeeded"))
    send(sapp, "refund.failed", refund(pi, r1, "failed"))  # Stripe ranks failed above succeeded
    with db("hyperchat_paymonitor") as conn:
        conn.execute("SELECT public.payment_reversal_monitor(500000)")
    with fixture_db() as conn:
        assert conn.execute("SELECT severity, message FROM public.system_alerts WHERE context ->> 'kind' = "
                            "'payment_refund_failed' AND context ->> 'key' = %s", (r1,)).fetchall() == [
            ("error", "refund_failed")]


def test_w4b_stripe_evidence_no_donation_holds_for_an_hour_is_alerted_once(sapp):
    pi = "pi_TESTw4bnone" + secrets.token_hex(4)
    fresh = ref("du_")
    assert send(sapp, "charge.dispute.created", dispute(pi, fresh, "needs_response")) == {"status": "integrity_pending"}
    old = ref("du_")
    with fixture_db() as conn:  # the same signed row, received two hours ago (append-only: a copy, as the owner)
        wid = conn.execute(
            "INSERT INTO public.payment_webhook_events SELECT (jsonb_populate_record(NULL::public.payment_webhook_events, "
            "to_jsonb(w) || jsonb_build_object('id', gen_random_uuid(), 'event_id', %s::text, 'body_sha256', "
            "sha256(convert_to(gen_random_uuid()::text, 'UTF8'))))).* "
            "FROM public.payment_webhook_events w WHERE w.id = (SELECT webhook_event_id FROM "
            "public.payment_integrity_pending WHERE provider_ref = %s) RETURNING id",
            (STRIPE_TEST_EVENT_PREFIX + secrets.token_hex(8), fresh)).fetchone()[0]
        conn.execute(
            "INSERT INTO public.payment_integrity_pending SELECT (jsonb_populate_record("
            "NULL::public.payment_integrity_pending, to_jsonb(p) || jsonb_build_object('id', gen_random_uuid(), "
            "'webhook_event_id', %s::uuid, 'provider_ref', %s::text, 'received_at', now() - interval '2 hours', "
            "'recorded_at', now() - interval '2 hours'))).* FROM public.payment_integrity_pending p "
            "WHERE p.provider_ref = %s", (wid, old, fresh))
    for _ in range(2):
        with db("hyperchat_paymonitor") as conn:
            conn.execute("SELECT public.payment_reversal_monitor(500000)")
    with fixture_db() as conn:
        rows = conn.execute("SELECT severity, context ->> 'provider_ref' FROM public.system_alerts WHERE "
                            "context ->> 'kind' = 'payment_evidence_unattributed' AND context ->> 'provider_ref' "
                            "IN (%s, %s)", (fresh, old)).fetchall()
    assert rows == [("critical", old)]  # the fresh one is still expected to be adopted by its completion


def test_w3_f2_on_postgresql_a_non_inr_stripe_loss_in_its_own_currency_is_accepted_as_a_mode_hold(sapp):
    """OD-1 (W4 B): the core accepts the evaluator's H-DISPUTE-MODE for a USD Stripe donation's USD loss (the donation's
    currency is set by the owner as a fixture: the test database has no non-INR exchange rate for a checkout)."""
    did, pi, _ = paid(sapp, "authtest-sr-f2")
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET currency = 'USD' WHERE id = %s", (did,))
    send(sapp, "charge.dispute.closed", dispute(pi, ref("du_"), "lost", currency="usd"))
    assert reversal(did)[:2] == (0, "H-DISPUTE-MODE")
    with db("hyperchat_readonly") as conn:
        assert conn.execute("SELECT reason FROM public.payment_payout_blocks WHERE donation_id = %s",
                            (did,)).fetchall() == [("accounting_hold",)]  # evaluated: no evaluation_pending


def test_w4b_pending_evidence_adopted_on_completion_blocks_the_donation_at_once(sapp):
    """Coordinator refinement 2a: pending Stripe evidence only alerts, because the completion that adopts it raises
    the donation's own block in the same transaction."""
    out, session = new_order(sapp, "authtest-sr-w4b-adopt")
    pi = "pi_" + "TEST" + secrets.token_hex(8)
    d1 = ref("du_")
    assert send(sapp, "charge.dispute.created", dispute(pi, d1, "needs_response")) == {"status": "integrity_pending"}
    raw_ = event(session, out["order_id"], intent=pi)
    assert post(sapp, raw_, header(sapp.secret, raw_)).json() == {"status": "completed"}
    did = state(out["order_id"])[6]
    with db("hyperchat_readonly") as conn:
        rows = conn.execute("SELECT reason, provider_ref FROM public.payment_payout_blocks WHERE donation_id = %s",
                            (did,)).fetchall()
    assert ("chargeback_open", d1) in rows


# ── OD-11 (a): H-BOTH and the owner's resolve-both (W4 C) ────────────────────────────────────────────────────────────

RESOLVE = "SELECT public.payment_accounting_resolve_both(%s, %s, %s)"


@pytest.fixture
def stripe_apply():
    """OD-2: accounting active with the Stripe dispute mode apply (moved while frozen); back to hold afterwards."""
    def to(mode):
        set_accounting("frozen")
        with fixture_db() as conn:
            conn.execute("SELECT public.payment_accounting_set_state('active', NULL, 'test-fixture', %s, NULL, %s)",
                         (f"test: the Stripe dispute mode {mode}", mode))
    to("apply")
    yield
    to("hold")


def _resolve(did: str, amount, run) -> str:
    with fixture_db() as conn:
        return conn.execute(RESOLVE, (did, amount, run)).fetchone()[0]


def _blocks(did: str) -> list:
    with db("hyperchat_readonly") as conn:
        return [r[0] for r in conn.execute("SELECT reason FROM public.payment_payout_blocks WHERE donation_id = %s "
                                           "ORDER BY 1", (did,)).fetchall()]


def test_w4c_a_refund_and_a_lost_dispute_hold_h_both_until_the_owner_resolves_it_within_its_bounds(sapp, stripe_apply):
    did, pi, sid = paid(sapp, "authtest-sr-w4c-both")
    send(sapp, "refund.updated", refund(pi, ref(), "succeeded"))  # R = 2500
    d1 = ref("du_")
    send(sapp, "charge.dispute.closed", dispute(pi, d1, "lost", amount=5000))  # L = 5000 (withdrawn)
    assert reversal(did)[:2] == (2500, "H-BOTH")
    assert _blocks(did) == ["accounting_hold"]
    run = _run("resolve-both", did)
    for amount in (4999, 7501, None):  # outside [max(R, L), min(captured, R + L)] = [5000, 7500]
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            _resolve(did, amount, run)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):  # the run must be resolve-both and cover the donation
        _resolve(did, 6000, _run("resolve-keep", did))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        _resolve(did, 6000, _run("resolve-both", paid(sapp, "authtest-sr-w4c-other")[0]))
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db("hyperchat_app") as conn:
        conn.execute(RESOLVE, (did, 6000, run))
    from tests.payments.test_ledger_db import as_role
    with pytest.raises(psycopg.errors.InsufficientPrivilege), as_role("hyperchat_ledger") as conn:
        conn.execute(RESOLVE, (did, 6000, run))
    assert _resolve(did, 6000, run) == "resolved"
    assert reversal(did) == (6000, None, ["F-BOTH"], Decimal("40.00"))
    assert totals(sid) == [("Ravi", Decimal("40.00"), 1)]
    assert _blocks(did) == []
    with fixture_db() as conn:
        assert conn.execute("SELECT cause, reversed_before_paise, reversed_after_paise, hold_before, hold_after, "
                            "run_id FROM public.donation_credit_events WHERE donation_id = %s AND cause = 'manual'",
                            (did,)).fetchone() == ("manual", 2500, 6000, "H-BOTH", None, run)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):  # nothing left to resolve
        _resolve(did, 6000, run)
    # the same evidence evaluated again: the resolution is acknowledged, not undone
    from tests.payments.test_accounting_db import _settle
    _settle(did)
    assert reversal(did)[:2] == (6000, None)
    # new evidence: held H-BOTH again, frozen at the resolved amount, and the payout block returns
    send(sapp, "refund.created", refund(pi, ref(), "pending", amount=1000))
    assert reversal(did)[:2] == (6000, "H-BOTH")
    assert _blocks(did) == ["accounting_hold", "refund_pending"]


def test_w4c_resolve_both_needs_the_stripe_mode_apply_and_an_active_state(sapp):
    set_accounting("active", "apply")  # the Razorpay mode apply does not open resolve-both: the Stripe mode is hold
    did, pi, _ = paid(sapp, "authtest-sr-w4c-mode")
    send(sapp, "refund.updated", refund(pi, ref(), "succeeded"))
    send(sapp, "charge.dispute.closed", dispute(pi, ref("du_"), "lost", amount=5000))
    assert reversal(did)[:2] == (2500, "H-BOTH")  # H-BOTH outranks the refunds-only H-DISPUTE-MODE
    run = _run("resolve-both", did)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        _resolve(did, 6000, run)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):  # keep releases only H-DISPUTE-MODE
        with fixture_db() as conn:
            conn.execute("SELECT public.payment_accounting_keep(%s, %s)", (did, _run("resolve-keep", did)))
    set_accounting("frozen")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        _resolve(did, 6000, _run("resolve-both", did))
    assert reversal(did)[:2] == (2500, "H-BOTH")


def test_w4c_the_core_accepts_h_both_only_for_a_stripe_refund_and_loss(sapp):
    did, pi, _ = paid(sapp, "authtest-sr-w4c-core")
    send(sapp, "refund.updated", refund(pi, ref(), "succeeded"))
    with pytest.raises(psycopg.errors.InvalidParameterValue), db("hyperchat_app") as conn:  # no counted loss
        conn.execute("SELECT public.donation_accounting_apply(%s, NULL, 'H-BOTH', '{}', '{}')", (did,))
    from tests.payments.test_accounting_db import _creator, _evidence, _paid, _ref
    rz, rpid = _paid(_creator())  # Razorpay: a refund and a loss is max(R, L), never H-BOTH
    _evidence(rz, rpid, "refund", _ref("refund"), "processed", 2500)
    _evidence(rz, rpid, "dispute", _ref("dispute"), "lost", at=1)
    with pytest.raises(psycopg.errors.InvalidParameterValue), db("hyperchat_app") as conn:
        conn.execute("SELECT public.donation_accounting_apply(%s, NULL, 'H-BOTH', '{}', '{}')", (rz,))


# ── W4 C: charge.refunded snapshots (reconciliation only) ───────────────────────────────────────────────────────────

def charge(pi: str, refunded: int, captured: int = 10000, currency: str = "inr", **over) -> dict:
    """The fields of a signed charge.refunded object V2 reads (shape of the W3 sandbox body)."""
    return {"object": "charge", "id": "ch_TEST" + pi[-8:], "payment_intent": pi, "amount": captured,
            "amount_captured": captured, "amount_refunded": refunded, "currency": currency, "refunded": False,
            "captured": True, "status": "succeeded", "livemode": False, **over}


def snapshots(pi: str) -> list:
    with fixture_db() as conn:
        return conn.execute("SELECT donation_id::text, amount_captured, amount_refunded, currency FROM "
                            "public.stripe_charge_snapshots WHERE provider_payment_id = %s ORDER BY recorded_at",
                            (pi,)).fetchall()


def test_w4c_a_charge_refunded_snapshot_is_recorded_and_settles_nothing(sapp):
    did, pi, _ = paid(sapp, "authtest-sr-w4c-snap")
    assert send(sapp, "charge.refunded", charge(pi, 2500)) == {"status": "integrity_recorded"}
    assert snapshots(pi) == [(did, 10000, 2500, "INR")]
    assert reversal(did) == (0, None, [], Decimal("100.00"))  # a snapshot is never a money input
    lone = "pi_TEST" + secrets.token_hex(8)
    assert send(sapp, "charge.refunded", charge(lone, 0)) == {"status": "integrity_recorded"}
    assert snapshots(lone) == [(None, 10000, 0, "INR")]  # no donation completed by it (yet)
    assert send(sapp, "charge.refunded", charge(pi, 20000)) == {"status": "no_order"}  # refunded above captured
    assert send(sapp, "charge.refunded", charge(pi, 1000), livemode=True) == {"status": "account_mismatch"}
    assert snapshots(pi) == [(did, 10000, 2500, "INR")]
    with pytest.raises(psycopg.errors.InsufficientPrivilege), fixture_db() as conn:  # append-only, even the owner
        conn.execute("UPDATE public.stripe_charge_snapshots SET amount_refunded = 0 WHERE provider_payment_id = %s",
                     (pi,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db("hyperchat_app") as conn:
        conn.execute("SELECT * FROM public.stripe_charge_snapshots")


@pytest.mark.parametrize("over", [{}, {"amount_refunded": 10001}, {"amount_refunded": 2.5}, {"currency": "INR"},
                                  {"payment_intent": "pi_"}, {"id": "txn_X"}, {"object": "refund"},
                                  {"amount_captured": True}, {"payment_intent": {"id": "pi_X"}}])
def test_w4c_the_sql_charge_parser_equals_the_python_twin(over):
    from app.payments import stripe_integrity
    body = stripe_event("charge.refunded", charge("pi_TESTtwin00000000", 2500, **over))
    with fixture_db() as conn:
        sql = conn.execute("SELECT public.stripe_charge_parse(%s)", (raw(body),)).fetchone()[0]
    assert sql == stripe_integrity.parse_charge(body)


# ── W4 C (C1): the reconciliation_mismatch block and alert ───────────────────────────────────────────────────────────

def _resolve_snapshots(pi: str) -> None:
    """The owner records why the PaymentIntent's snapshots are harmless (0084's audited resolution)."""
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.payment_evidence_mismatch_resolutions (webhook_event_id, reason) "
                     "SELECT sn.webhook_event_id, 'test: the refund failed at Stripe, the snapshot is stale' "
                     "FROM public.stripe_charge_snapshots sn WHERE sn.provider_payment_id = %s "
                     "ON CONFLICT DO NOTHING", (pi,))


def test_w4c_a_snapshot_above_the_evidence_blocks_at_once_until_resolved_and_a_new_one_blocks_again(sapp):
    did, pi, _ = paid(sapp, "authtest-sr-w4c-recon")
    send(sapp, "charge.refunded", charge(pi, 2500))
    assert "reconciliation_mismatch" in _blocks(did)  # no refund evidence yet: no grace for the block
    r1 = ref()
    send(sapp, "refund.updated", refund(pi, r1, "succeeded"))
    assert "reconciliation_mismatch" not in _blocks(did)  # evidence 2500 = snapshot
    send(sapp, "refund.failed", refund(pi, r1, "failed"))  # succeeded then failed: the snapshot stays at 2500
    assert "reconciliation_mismatch" in _blocks(did)
    _resolve_snapshots(pi)
    assert "reconciliation_mismatch" not in _blocks(did)
    send(sapp, "charge.refunded", charge(pi, 3000))  # a later unresolved snapshot blocks again
    assert "reconciliation_mismatch" in _blocks(did)
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.payout_blocks_in_force(%s, now()) "
                            "WHERE reason = 'reconciliation_mismatch'",
                            (state_sid(did),)).fetchone()[0] == 1


def state_sid(did: str) -> str:
    with db() as conn:
        return conn.execute("SELECT streamer_id::text FROM public.donations WHERE id = %s", (did,)).fetchone()[0]


def test_w4c_evidence_above_the_snapshot_and_another_currency(sapp):
    did, pi, _ = paid(sapp, "authtest-sr-w4c-above")
    send(sapp, "refund.updated", refund(pi, ref(), "succeeded", amount=4000))
    send(sapp, "charge.refunded", charge(pi, 2500))
    assert "reconciliation_mismatch" not in _blocks(did)  # evidence above the snapshot: I17 attention, no block
    send(sapp, "charge.refunded", charge(pi, 1000, currency="usd"))  # another currency than the donation's
    assert "reconciliation_mismatch" in _blocks(did)


def test_w4c_a_snapshot_before_the_refund_event_and_before_the_completion(sapp):
    out, session = new_order(sapp, "authtest-sr-w4c-early")
    pi = "pi_" + "TEST" + secrets.token_hex(8)
    send(sapp, "charge.refunded", charge(pi, 2500))
    assert snapshots(pi) == [(None, 10000, 2500, "INR")]  # no donation yet: nothing to compare
    raw_ = event(session, out["order_id"], intent=pi)
    assert post(sapp, raw_, header(sapp.secret, raw_)).json() == {"status": "completed"}
    did = state(out["order_id"])[6]
    assert "reconciliation_mismatch" in _blocks(did)  # the completion makes the comparison
    send(sapp, "refund.updated", refund(pi, ref(), "succeeded"))
    assert "reconciliation_mismatch" not in _blocks(did)


def test_w4c_the_monitor_alerts_a_mismatch_once_after_an_hour(sapp):
    did, pi, _ = paid(sapp, "authtest-sr-w4c-alert")
    send(sapp, "charge.refunded", charge(pi, 2500))
    with db("hyperchat_paymonitor") as conn:
        conn.execute("SELECT public.payment_reversal_monitor(500000)")
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.system_alerts WHERE context ->> 'kind' = "
                            "'payment_reconciliation_mismatch' AND context ->> 'payment_id' = %s",
                            (pi,)).fetchone()[0] == 0  # younger than an hour: the block only
        conn.execute("ALTER TABLE public.stripe_charge_snapshots DISABLE TRIGGER stripe_charge_snapshots_guard")
        conn.execute("UPDATE public.stripe_charge_snapshots SET recorded_at = now() - interval '2 hours' "
                     "WHERE provider_payment_id = %s", (pi,))  # fixture: an aged snapshot (scratch database)
        conn.execute("ALTER TABLE public.stripe_charge_snapshots ENABLE TRIGGER stripe_charge_snapshots_guard")
    for _ in range(2):
        with db("hyperchat_paymonitor") as conn:
            conn.execute("SELECT public.payment_reversal_monitor(500000)")
    with fixture_db() as conn:
        assert conn.execute("SELECT severity, message, context ->> 'donation_id', context ->> 'key' FROM "
                            "public.system_alerts WHERE context ->> 'kind' = 'payment_reconciliation_mismatch' "
                            "AND context ->> 'payment_id' = %s", (pi,)).fetchall() == [
            ("critical", "reconciliation_mismatch", did, pi + "/2500")]


# ── W4 C (C4): the early fraud warning ───────────────────────────────────────────────────────────────────────────────

def test_w4c_an_early_fraud_warning_is_ignored_and_alerted_once_with_ids_only(sapp):
    did, pi, _ = paid(sapp, "authtest-sr-w4c-efw")
    efw = {"object": "radar.early_fraud_warning", "id": "issfr_TEST" + secrets.token_hex(6), "actionable": True,
           "charge": "ch_TEST" + pi[-8:], "payment_intent": pi, "fraud_type": "made_with_stolen_card"}
    for _ in range(2):
        assert send(sapp, "radar.early_fraud_warning.created", efw) == {"status": "ignored"}
    with fixture_db() as conn:
        assert conn.execute("SELECT severity, context - 'key' FROM public.system_alerts WHERE context ->> 'kind' = "
                            "'payment_early_fraud_warning' AND context ->> 'warning_id' = %s", (efw["id"],)).fetchall() == [
            ("error", {"kind": "payment_early_fraud_warning", "provider": "stripe", "warning_id": efw["id"],
                       "payment_id": pi, "charge_id": efw["charge"], "donation_id": did})]
    assert reversal(did) == (0, None, [], Decimal("100.00")) and _blocks(did) == []
    assert send(sapp, "radar.early_fraud_warning.created", efw, livemode=True) == {"status": "account_mismatch"}


# ── W4 C (OD-2): the Stripe dispute mode ─────────────────────────────────────────────────────────────────────────────

FP_0034 = """SELECT md5(ROW((SELECT x.provider_payment_id FROM public.donations x WHERE x.id = %(d)s),
        (SELECT s.{mode} FROM public.payment_accounting_state s),
        (SELECT string_agg(ROW(c.provider_ref, c.kind, c.match_type, c.provider_payment_id, c.status, c.phase,
                               c.amount_paise, c.amount_deducted_paise, c.currency, c.conflicting)::text,
                           ',' ORDER BY c.provider_ref)
           FROM public.payment_integrity_current c WHERE c.donation_id = %(d)s))::text)"""


def test_w4c_od2_the_fingerprint_takes_the_gateway_mode_and_razorpay_stays_byte_identical(sapp):
    from tests.payments.test_accounting_db import _creator, _evidence, _paid, _ref
    rz, rpid = _paid(_creator())
    _evidence(rz, rpid, "refund", _ref("refund"), "processed", 2500)
    st, pi, _ = paid(sapp, "authtest-sr-w4c-fp")
    send(sapp, "refund.updated", refund(pi, ref(), "succeeded"))
    with fixture_db() as conn:
        fp = lambda d: conn.execute("SELECT public.payment_evidence_fp(%s)", (d,)).fetchone()[0]  # noqa: E731
        assert fp(rz) == conn.execute(FP_0034.format(mode="dispute_mode"), {"d": rz}).fetchone()[0]  # 0034's
        assert fp(st) == conn.execute(FP_0034.format(mode="stripe_dispute_mode"), {"d": st}).fetchone()[0]
        rz_before, st_before = fp(rz), fp(st)
    set_accounting("frozen")
    with fixture_db() as conn:
        conn.execute("SELECT public.payment_accounting_set_state(NULL, NULL, 'test-fixture', "
                     "'test: the Stripe mode alone', NULL, 'apply')")
        assert (conn.execute("SELECT public.payment_evidence_fp(%s)", (rz,)).fetchone()[0],
                conn.execute("SELECT public.payment_evidence_fp(%s)", (st,)).fetchone()[0] != st_before) == (
            rz_before, True)
        conn.execute("SELECT public.payment_accounting_set_state(NULL, NULL, 'test-fixture', "
                     "'test: the Stripe mode back', NULL, 'hold')")
    with db("hyperchat_readonly") as conn:  # the Stripe donation's evaluation is pending again until re-evaluated
        assert conn.execute("SELECT count(*) FROM public.payment_payout_blocks WHERE donation_id = %s AND reason = "
                            "'evaluation_pending'", (st,)).fetchone()[0] == 0  # the same fp again: evaluated
    set_accounting("active", "apply")


def test_w4c_od2_f5_a_mode_moves_with_the_state_only_out_of_off_or_frozen_and_one_gateway_at_a_time(sapp):
    set_accounting("frozen")
    change = "SELECT public.payment_accounting_set_state(%s, %s, 'test-fixture', 'test: an F-5 change', NULL, %s)"
    with fixture_db() as conn:
        with pytest.raises(psycopg.errors.InvalidParameterValue), conn.transaction():
            conn.execute(change, (None, "hold", "apply"))  # both gateways in one change (OD-2)
        assert conn.execute(change, ("active", None, "apply")).fetchone()[0] == "active"  # F-5: one call
        with pytest.raises(psycopg.errors.InvalidParameterValue), conn.transaction():
            conn.execute(change, (None, None, "hold"))  # active stays locked
        assert conn.execute("SELECT from_state, to_state, from_mode, to_mode, from_stripe_mode, to_stripe_mode "
                            "FROM public.payment_accounting_events ORDER BY id DESC LIMIT 1").fetchone() == (
            "frozen", "active", "apply", "apply", "hold", "apply")
        assert conn.execute(change, ("frozen", None, None)).fetchone()[0] == "frozen"
        assert conn.execute(change, ("active", None, "hold")).fetchone()[0] == "active"
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db("hyperchat_app") as conn:
        conn.execute(change, ("frozen", None, None))


def test_w4c_od2_a_stripe_loss_is_applied_only_in_stripe_mode_apply(sapp):
    set_accounting("frozen")
    with fixture_db() as conn:
        conn.execute("SELECT public.payment_accounting_set_state('active', NULL, 'test-fixture', "
                     "'test: Stripe apply for this test', NULL, 'apply')")
    try:
        did, pi, sid = paid(sapp, "authtest-sr-w4c-apply")
        d1 = ref("du_")
        send(sapp, "charge.dispute.closed", dispute(pi, d1, "lost", amount=4000))
        assert reversal(did) == (4000, None, [], Decimal("60.00"))  # OD-1: counted in the charge currency
    finally:
        set_accounting("frozen")
        with fixture_db() as conn:
            conn.execute("SELECT public.payment_accounting_set_state(NULL, NULL, 'test-fixture', "
                         "'test: Stripe back to hold', NULL, 'hold')")
        set_accounting("active", "apply")
