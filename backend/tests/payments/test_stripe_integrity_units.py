"""app.payments.stripe_integrity (reversals plan 03 §3.1): the Python twin of public.stripe_integrity_parse.

The bodies are written from Stripe's docs (UNCONFIRMED until the sandbox capture, OD-10; see stripe_integrity_corpus).
"""

import importlib.util
from pathlib import Path

import pytest

from app.payments import stripe_integrity as si
from app.payments.razorpay import webhook_json
from tests.payments.stripe_integrity_corpus import corpus, dispute_object, event, raw, refund_object

MIGRATION = next((Path(__file__).resolve().parents[3] / "database" / "migrations" / "versions")
                 .glob("*_stripe_reversal_accounting.py"))


def _migration():
    spec = importlib.util.spec_from_file_location("_stripe_rev_a", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse(body: dict):
    return si.parse(webhook_json(raw(body)))


def test_the_migration_and_the_module_share_their_tables():
    m = _migration()
    assert set(m.REFUND_EVENTS) == si.REFUND_EVENTS and set(m.DISPUTE_EVENTS) == si.DISPUTE_EVENTS
    assert m.REFUND_STATUS == si.REFUND_STATUS and m.DISPUTE_STATUS == si.DISPUTE_STATUS
    assert m.EPOCH_MAX == si._EPOCH_MAX
    for kind, pattern in m.REF_PATTERN.items():
        assert pattern.rstrip("$") + "\\Z" == si._REF[kind].pattern
    assert m.PI_PATTERN.rstrip("$") + "\\Z" == si.PAYMENT_INTENT.pattern
    assert m.CHARGE_PATTERN.rstrip("$") + "\\Z" == si.CHARGE.pattern


@pytest.mark.parametrize("status, expected", [("pending", "pending"), ("requires_action", "pending"),
                                              ("succeeded", "processed"), ("failed", "failed"),
                                              ("canceled", "failed")])
def test_refund_statuses_map_to_pay15(status, expected):
    e = parse(event("refund.updated", refund_object(status=status)))
    assert (e.kind, e.status, e.phase, e.provider_status, e.complete) == ("refund", expected, None, status, True)
    assert (e.provider_ref, e.payment_id, e.charge_id, e.amount, e.currency) == ("re_TEST1", "pi_TEST1", "ch_TEST1",
                                                                                2500, "USD")


@pytest.mark.parametrize("status", sorted(si.DISPUTE_STATUS))
def test_dispute_statuses_map_to_phase_and_status(status):
    e = parse(event("charge.dispute.updated", dispute_object(status=status)))
    assert (e.phase, e.status) == si.DISPUTE_STATUS[status] and e.complete
    assert (e.bt_withdrawals, e.bt_reinstatements, e.respond_by) == (1, 0, 1767225600)


def test_an_unknown_status_is_kept_raw_and_never_complete():
    r = parse(event("refund.updated", refund_object(status="reversed")))
    d = parse(event("charge.dispute.updated", dispute_object(status="arbitration")))
    assert (r.provider_status, r.status, r.complete) == ("reversed", "pending", False)
    assert (d.provider_status, d.phase, d.status, d.complete) == ("arbitration", "chargeback", "open", False)


@pytest.mark.parametrize("bt, counts", [([], (0, 0)), ([{"amount": -1}], (1, 0)),
                                        ([{"amount": -1}, {"amount": 1}], (1, 1)),
                                        ([{"amount": 0}], (None, None)), ([{"amount": -1.0}], (None, None)),
                                        (["txn_X"], (None, None)), ({"amount": -1}, (None, None)),
                                        ([{"amount": True}], (None, None))])
def test_balance_transactions_are_read_for_their_sign_only(bt, counts):
    e = parse(event("charge.dispute.closed", dispute_object(status="lost", balance_transactions=bt)))
    assert (e.bt_withdrawals, e.bt_reinstatements) == counts
    assert e.complete is (counts[0] is not None)


@pytest.mark.parametrize("over", [{"id": "rfnd_X"}, {"id": "re_X\n"}, {"payment_intent": None},
                                  {"payment_intent": "pay_X"}, {"object": "charge"}])
def test_no_reference_or_payment_intent_means_no_evidence(over):
    assert parse(event("refund.updated", refund_object(**over))) is None


@pytest.mark.parametrize("t", ["charge.refunded", "checkout.session.completed", "charge.refund.updated", "unknown"])
def test_other_events_are_not_evidence(t):
    assert parse(event(t, refund_object())) is None


def test_amounts_and_times_are_integer_tokens_only():
    for amount in (25.0, "2500", True, -1, 10 ** 18):
        assert parse(event("refund.updated", refund_object(amount=amount))).amount is None
    assert parse(event("refund.updated", refund_object(amount=10 ** 17))).amount == 10 ** 17
    assert parse(event("refund.updated", refund_object(), created="1764547200")).provider_event_at is None


def test_every_corpus_body_parses_without_raising():
    for name, body in corpus().items():
        try:
            payload = webhook_json(body)
        except ValueError:
            continue
        si.parse(payload)  # never raises: None or Evidence
