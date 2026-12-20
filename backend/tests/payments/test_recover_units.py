"""The single-operator recovery CLI (app.payments.recover, migration 0053 SEC-04) without a database: the three
Razorpay lookups of design §8.1, the tool's own agreement check, and that it stops (nothing asked of the database)
on any provider error, several or no captures, or a disagreement. test_recover_db.py runs it against PostgreSQL."""

import asyncio
import dataclasses
from decimal import Decimal

import pytest

from app.payments import recover
from app.payments.razorpay import RazorpayError
from tests.payments.fakes import PAYER_EMAIL, FakeRazorpay


class Account:
    name = "primary"


ORDER = "order_TESTrec0001"


def donation(**kw) -> dict:
    return {"order_id": "creator_rp_1_abcdefgh", "provider_order_id": ORDER, "payment_account": "primary",
            "amount": Decimal("100.00"), "currency": "INR", "amount_inr": Decimal("100.00"),
            "payment_status": "pending", "imported": False, **kw}


def gather(rz):
    return asyncio.run(recover.gather(rz, Account(), ORDER))


def test_three_lookups_with_hashes_and_never_the_bodies():
    rz = FakeRazorpay()
    rz.captured(ORDER, 10000, status="failed")
    p = rz.captured(ORDER, 10000)
    ev = gather(rz)
    assert [c[2] for c in rz.calls if c[0] == "evidence"] == [f"/orders/{ORDER}", f"/orders/{ORDER}/payments",
                                                              f"/payments/{p.id}"]
    assert ev["payment"] == {"id": p.id, "order_id": ORDER, "status": "captured", "captured": True, "amount": 10000,
                             "currency": "INR", "amount_refunded": 0, "refund_status": None,
                             "refund_keys_present": True}
    assert ev["order"]["status"] == "paid" and ev["payments"] == {"captured": 1}
    assert all(len(h) == 64 for h in ev["sha256"].values()) and PAYER_EMAIL not in str(ev)
    assert recover.agrees(donation(), ev) is None


@pytest.mark.parametrize("captures", [0, 2])
def test_no_or_several_captures_stop_before_the_payment_is_fetched(captures):
    rz = FakeRazorpay()
    for _ in range(captures):
        rz.captured(ORDER, 10000)
    with pytest.raises(recover.Stop, match=f"captured_payments_{captures}"):
        gather(rz)
    assert not any(c[2].startswith("/payments/") for c in rz.calls if c[0] == "evidence")


@pytest.mark.parametrize("reason", ["network", "auth", "not_found", "bad_response"])
def test_a_provider_error_stops(reason):
    rz = FakeRazorpay()
    rz.captured(ORDER, 10000)
    rz.fail["evidence"] = reason
    with pytest.raises(recover.Stop, match=f"razorpay_{reason}"):
        gather(rz)


@pytest.mark.parametrize("change, amount, currency, reason", [
    ({}, 9999, "INR", "amount_mismatch"), ({}, 10000, "USD", "currency_mismatch"),
    ({"payment_status": "success"}, 10000, "INR", "payment_status_success"),
    ({"imported": True}, 10000, "INR", "not_a_v2_checkout"),
    ({"provider_order_id": "order_TESTelse0001"}, 10000, "INR", "order_mismatch"),
])
def test_the_tool_refuses_a_disagreement_itself(change, amount, currency, reason):
    rz = FakeRazorpay()
    rz.captured(ORDER, amount, currency)
    assert recover.agrees(donation(**change), gather(rz)) == reason


@pytest.mark.parametrize("answer, reason", [
    ({"amount_refunded": 2500, "refund_status": "partial"}, "payment_refunded"),
    ({"amount_refunded": 1, "refund_status": None}, "payment_refunded"),
    ({"amount_refunded": 0, "refund_status": "partial"}, "payment_refunded"),
    ({"amount_refunded": None}, "refund_state_unknown"), ({"amount_refunded": "0"}, "refund_state_unknown"),
    ({"amount_refunded": 0.0}, "refund_state_unknown"), ({"amount_refunded": False}, "refund_state_unknown"),
    ({"amount_refunded": -1}, "refund_state_unknown"), ("absent", "refund_state_unknown"),
    ({"amount_refunded": 0, "refund_status": 5}, "refund_state_unknown"),
])
def test_a_refunded_payment_or_an_unreadable_refund_state_stops(answer, reason):
    """Q92-G3: Razorpay keeps a partly refunded payment 'captured'; a recovery credits the full amount."""
    rz = FakeRazorpay()
    rz.captured(ORDER, 10000)
    evidence = rz.evidence

    async def changed(account, path):
        data, sha, rid = await evidence(account, path)
        if path.startswith("/payments/"):
            data = {k: v for k, v in data.items() if k != "amount_refunded"} if answer == "absent" else data | answer
        return data, sha, rid
    rz.evidence = changed
    assert recover.agrees(donation(), gather(rz)) == reason


@pytest.mark.parametrize("payment, reason", [
    ({"amount_refunded": 0}, "refund_state_unknown"),  # refund_status absent: never read as "no refund"
    ({"refund_status": None}, "refund_state_unknown"),  # amount_refunded absent
    ({}, "refund_state_unknown"),
    ({"amount_refunded": 0, "refund_status": None}, None),  # the only pass: an explicit null with 0
    ({"amount_refunded": 0, "refund_status": "partial"}, "payment_refunded"),
    ({"amount_refunded": 0, "refund_status": "full"}, "payment_refunded"),
    ({"amount_refunded": 10000, "refund_status": "full"}, "payment_refunded"),
    ({"amount_refunded": 2500, "refund_status": None}, "payment_refunded"),
])
def test_an_absent_refund_key_is_unknown_and_only_an_explicit_null_with_zero_passes(payment, reason):
    """Owner condition on #406: Razorpay's payment always carries refund_status (null | partial | full) and
    amount_refunded, so an absent key is outside the contract and fails closed."""
    rz = FakeRazorpay()
    rz.captured(ORDER, 10000)
    evidence = rz.evidence

    async def changed(account, path):
        data, sha, rid = await evidence(account, path)
        if path.startswith("/payments/"):
            data = {k: v for k, v in data.items() if k not in ("amount_refunded", "refund_status")} | payment
        return data, sha, rid
    rz.evidence = changed
    assert recover.agrees(donation(), gather(rz)) == reason


def test_a_fully_refunded_payment_stops():
    """It reads 'refunded', so the order's list holds no captured payment. Were it captured in the list and refunded
    a moment later, the payment's own answer stops it."""
    rz = FakeRazorpay()
    p = rz.captured(ORDER, 10000, status="refunded")
    with pytest.raises(recover.Stop, match="captured_payments_0"):
        gather(rz)
    rz.order_payment_lists[ORDER] = [dataclasses.replace(p, status="captured")]
    assert recover.agrees(donation(), gather(rz)) == "not_captured"


def test_the_typed_amount_is_the_databases_rendering():
    assert recover.ack_text(donation(amount=Decimal("6000.00"))) == "6000.00 INR"


def test_a_short_reason_or_no_operator_stops_before_anything(capsys):
    import argparse
    args = argparse.Namespace(order="x", operator="op", reason="short")
    assert asyncio.run(recover.run(None, args, client=FakeRazorpay(), connect=lambda role: 1 / 0)) == 2
    assert "operator_and_reason_required" in capsys.readouterr().out


def test_the_client_hashes_the_exact_response_bytes():
    import hashlib

    import httpx

    from app.payments.razorpay import RazorpayClient
    from pydantic import SecretStr

    body = b'{"id": "order_TESTx1", "amount": 100}'

    def handler(request):
        return httpx.Response(200, content=body, headers={"x-razorpay-request-id": "req_TESTabc"})

    class A:
        key_id, key_secret = "rzp_test_x", SecretStr("TEST-ONLY")
    client = RazorpayClient(transport=httpx.MockTransport(handler))
    data, digest, rid = asyncio.run(client.evidence(A(), "/orders/order_TESTx1"))
    assert data == {"id": "order_TESTx1", "amount": 100} and digest == hashlib.sha256(body).hexdigest()
    assert rid == "req_TESTabc"

    def failing(request):
        return httpx.Response(503)
    with pytest.raises(RazorpayError):
        asyncio.run(RazorpayClient(transport=httpx.MockTransport(failing)).evidence(A(), "/orders/order_TESTx1"))
