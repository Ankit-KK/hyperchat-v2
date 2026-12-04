"""Stripe refund / dispute webhook bodies for the golden test: public.stripe_integrity_parse must give exactly
app.payments.stripe_integrity.parse (over razorpay.webhook_json, the route's strict reader) on every one.

UNCONFIRMED: these bodies are written from Stripe's documentation (refund, dispute and event objects, read 2026-12-01;
reversals plan 02), not captured from Stripe. Sandbox gate S-1 / S-2 (OD-10) replaces them with scrubbed test-mode
captures; until then every id prefix, field shape and the balance-transaction element shape is an assumption."""

import json

REFUND_EVENTS = ("refund.created", "refund.updated", "refund.failed")
DISPUTE_EVENTS = ("charge.dispute.created", "charge.dispute.updated", "charge.dispute.closed",
                  "charge.dispute.funds_withdrawn", "charge.dispute.funds_reinstated")
REFUND_STATUSES = ("pending", "requires_action", "succeeded", "failed", "canceled")
DISPUTE_STATUSES = ("warning_needs_response", "warning_under_review", "warning_closed", "prevented", "needs_response",
                    "under_review", "won", "lost", "appeal_needs_response", "appeal_under_review")


def refund_object(**over) -> dict:
    obj = {"id": "re_TEST1", "object": "refund", "amount": 2500, "currency": "usd", "status": "succeeded",
           "charge": "ch_TEST1", "payment_intent": "pi_TEST1", "reason": "requested_by_customer",
           "balance_transaction": "txn_TEST1", "metadata": {}}
    return {**obj, **over}


def dispute_object(**over) -> dict:
    obj = {"id": "du_TEST1", "object": "dispute", "amount": 10000, "currency": "usd", "status": "needs_response",
           "charge": "ch_TEST1", "payment_intent": "pi_TEST1", "reason": "fraudulent",
           "balance_transactions": [{"id": "txn_TESTW", "object": "balance_transaction", "amount": -10000,
                                     "currency": "usd", "fee": 1500}],
           "evidence_details": {"due_by": 1767225600, "has_evidence": False}, "is_charge_refundable": False}
    return {**obj, **over}


def event(event_type: str, obj: dict, **over) -> dict:
    return {"id": "evt_TEST1", "object": "event", "type": event_type, "livemode": False, "created": 1764547200,
            "api_version": "2024-06-20", "data": {"object": obj}, **over}


def raw(body) -> bytes:
    return json.dumps(body).encode()


def corpus() -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for t in REFUND_EVENTS:
        for s in REFUND_STATUSES:
            out[f"{t} {s}"] = raw(event(t, refund_object(status=s)))
        for key in ("amount", "currency", "status", "charge", "reason"):
            obj = refund_object()
            del obj[key]
            out[f"{t} -{key}"] = raw(event(t, obj))
    for t in DISPUTE_EVENTS:
        for s in DISPUTE_STATUSES:
            out[f"{t} {s}"] = raw(event(t, dispute_object(status=s)))
        for key in ("amount", "currency", "status", "charge", "reason", "balance_transactions", "evidence_details"):
            obj = dispute_object()
            del obj[key]
            out[f"{t} -{key}"] = raw(event(t, obj))
    # the funds evidence: none / withdrawn / reinstated / anomalous / unreadable
    bt = {"none": [], "withdrawn": [{"amount": -10000}], "reinstated": [{"amount": -10000}, {"amount": 10000}],
          "two withdrawals": [{"amount": -5000}, {"amount": -5000}], "reinstated only": [{"amount": 10000}],
          "zero": [{"amount": 0}], "float": [{"amount": -1.5}], "string": [{"amount": "-100"}],
          "id only": ["txn_X"], "object": {"amount": -1}, "bool": [{"amount": True}],
          "huge": [{"amount": -10 ** 19}]}
    for name, value in bt.items():
        out[f"dispute bt {name}"] = raw(event("charge.dispute.closed", dispute_object(status="lost",
                                                                                     balance_transactions=value)))
    # ids, types and values a careless reader accepts
    edits = {
        "refund wrong prefix": refund_object(id="rfnd_X"), "refund id newline": refund_object(id="re_X\n"),
        "refund id long": refund_object(id="re_" + "a" * 251), "refund pyr": refund_object(id="pyr_X"),
        "no pi": refund_object(payment_intent=None), "pi wrong": refund_object(payment_intent="pay_X"),
        "pi object": refund_object(payment_intent={"id": "pi_X"}), "charge py": refund_object(charge="py_X"),
        "charge wrong": refund_object(charge="txn_X"), "amount float": refund_object(amount=25.0),
        "amount exp": refund_object(amount=2.5e3), "amount negative": refund_object(amount=-1),
        "amount string": refund_object(amount="2500"), "amount bool": refund_object(amount=True),
        "amount 18 digits": refund_object(amount=10 ** 17), "amount 19 digits": refund_object(amount=10 ** 18),
        "currency upper": refund_object(currency="USD"), "currency long": refund_object(currency="usdt"),
        "status upper": refund_object(status="SUCCEEDED"), "status weird": refund_object(status="reversed"),
        "status long": refund_object(status="a" * 41), "reason weird": refund_object(reason="a b"),
        "wrong object": refund_object(object="charge"),
    }
    for name, obj in edits.items():
        out[name] = raw(event("refund.updated", obj))
    out["dispute dp"] = raw(event("charge.dispute.created", dispute_object(id="dp_X")))
    out["dispute wrong prefix"] = raw(event("charge.dispute.created", dispute_object(id="disp_X")))
    out["dispute due float"] = raw(event("charge.dispute.created",
                                         dispute_object(evidence_details={"due_by": 1767225600.0})))
    out["dispute due 2100"] = raw(event("charge.dispute.created",
                                        dispute_object(evidence_details={"due_by": 4102444800})))
    out["dispute as refund event"] = raw(event("refund.updated", dispute_object()))
    out["refund as dispute event"] = raw(event("charge.dispute.updated", refund_object()))
    out["created string"] = raw(event("refund.updated", refund_object(), created="1764547200"))
    out["created missing"] = raw({k: v for k, v in event("refund.updated", refund_object()).items() if k != "created"})
    out["type list"] = raw(event("refund.updated", refund_object(), type=["refund.updated"]))
    out["charge.refunded"] = raw(event("charge.refunded", {"id": "ch_X", "object": "charge", "amount_refunded": 1}))
    out["checkout"] = raw(event("checkout.session.completed", {"id": "cs_X", "object": "checkout.session"}))
    out["data list"] = raw({**event("refund.updated", refund_object()), "data": [refund_object()]})
    out["not an object"] = raw([1, 2])
    out["duplicate keys"] = (b'{"type": "refund.updated", "created": 1764547200, "data": {"object": '
                             b'{"object": "refund", "id": "re_A", "id": "re_B", "payment_intent": "pi_X", '
                             b'"amount": 5, "amount": 7, "currency": "usd", "status": "succeeded"}}}')
    out["unicode id"] = raw(event("refund.updated", refund_object(id="re_é")))
    return out
