"""Test doubles for Phase 7: a scripted Razorpay client and payload/signature helpers. Every key, secret and
id here is a TEST-ONLY value; nothing talks to Razorpay."""

import asyncio
import hashlib
import hmac
import itertools
import json
import secrets

from app.payments.razorpay import Order, Payment, RazorpayError

PAYER_EMAIL = "payer.secret@example.invalid"  # payer details inside webhook payloads: must never be logged
PAYER_CONTACT = "+919999012345"
OTHER_SECRET = "TEST-ONLY-not-a-configured-razorpay-secret"  # signs as no account of ours


def razorpay_env() -> dict[str, str]:
    """Random TEST-ONLY Razorpay settings (env var name -> value) for the one account (D6: primary)."""
    values = {}
    for account in ("PRIMARY",):
        values[f"HYPERCHAT_RAZORPAY_{account}_KEY_ID"] = f"rzp_test_TESTONLY{account[0]}{secrets.token_hex(4)}"
        values[f"HYPERCHAT_RAZORPAY_{account}_KEY_SECRET"] = f"TEST-ONLY-ks-{secrets.token_hex(12)}"
        values[f"HYPERCHAT_RAZORPAY_{account}_WEBHOOK_SECRET"] = f"TEST-ONLY-wh-{secrets.token_hex(12)}"
    return values


def sign(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def webhook_body(event: str, order_id: str | None, payment_id: str | None, amount: int, currency: str = "INR",
                 status: str = "captured", created_at: int = 1_800_000_000) -> bytes:
    entity = {"id": payment_id, "entity": "payment", "amount": amount, "currency": currency, "status": status,
              "order_id": order_id, "method": "upi", "vpa": "payer@okaxis", "email": PAYER_EMAIL,
              "contact": PAYER_CONTACT, "notes": [], "fee": 0}
    return json.dumps({"entity": "event", "account_id": "acc_TESTONLY", "event": event, "contains": ["payment"],
                       "payload": {"payment": {"entity": entity}}, "created_at": created_at}).encode()


DISPUTE_STATUS = {"created": "open", "under_review": "under_review", "action_required": "open", "won": "won",
                  "lost": "lost", "closed": "closed"}
REFUND_STATUS = {"created": "pending", "processed": "processed", "failed": "failed", "speed_changed": "pending"}


def integrity_body(event: str, *, ref: str, payment_id: str, order_id: str | None, amount: int = 10000,
                   currency: str = "INR", status: str | None = None, phase: str = "chargeback",
                   amount_deducted: int = 0, created_at: int | None = 1_800_000_000, omit: tuple = (),
                   payment: dict | None = None, omit_payment: tuple = ()) -> bytes:
    """A Razorpay dispute / refund webhook as documented (payload.<dispute|refund>.entity next to the payment entity,
    which carries the payer's contact details: they must never be stored or logged). `payment` overrides payment-entity
    fields (e.g. amount, amount_refunded, id, currency); `omit_payment` drops some (PAY-15 stage 5b snapshot tests)."""
    kind = "dispute" if event.startswith("payment.dispute.") else "refund"
    suffix = event.rsplit(".", 1)[1]
    if kind == "dispute":
        entity = {"id": ref, "entity": "dispute", "payment_id": payment_id, "amount": amount, "currency": currency,
                  "amount_deducted": amount_deducted, "reason_code": "chargeback_fraud", "respond_by": 1_800_600_000,
                  "status": status or DISPUTE_STATUS[suffix], "phase": phase, "created_at": created_at}
    else:
        entity = {"id": ref, "entity": "refund", "payment_id": payment_id, "amount": amount, "currency": currency,
                  "status": status or REFUND_STATUS[suffix], "speed_requested": "normal", "notes": []}
    for key in omit:
        entity.pop(key, None)
    payment = {"id": payment_id, "entity": "payment", "amount": amount, "currency": currency, "status": "captured",
               "order_id": order_id, "method": "card", "email": PAYER_EMAIL, "contact": PAYER_CONTACT,
               "amount_refunded": amount if kind == "refund" else 0, **(payment or {})}
    for key in omit_payment:
        payment.pop(key, None)
    return json.dumps({"entity": "event", "account_id": "acc_TESTONLY", "event": event, "contains": [kind, "payment"],
                       "payload": {kind: {"entity": entity}, "payment": {"entity": payment}},
                       "created_at": created_at}).encode()


class FakeRazorpay:
    """Orders get ids order_TEST<n>; payments are scripted per id. `barrier` (an asyncio.Barrier created in the
    app's loop) makes concurrent fetches line up so their completions really race."""

    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self.orders: list[dict] = []
        self.payments: dict[str, Payment] = {}
        self.order_payment_lists: dict[str, list[Payment]] = {}
        self.fail: dict[str, str] = {}  # operation -> RazorpayError reason
        self.probe_result = "ok"
        self.refunded: dict[str, int] = {}  # payment id -> amount_refunded (a partly refunded one stays captured)
        self.calls: list[tuple] = []
        self.barrier: asyncio.Barrier | None = None

    def _maybe_fail(self, op: str) -> None:
        if op in self.fail:
            raise RazorpayError(self.fail[op])

    async def create_order(self, account, *, amount, currency, receipt) -> Order:
        self.calls.append(("create_order", account.name, amount, currency, receipt))
        self._maybe_fail("create_order")
        order = Order(f"order_TEST{next(self._ids)}{secrets.token_hex(3)}", amount, currency, "created")
        self.orders.append({"id": order.id, "account": account.name, "amount": amount, "currency": currency,
                            "receipt": receipt})
        return order

    async def fetch_payment(self, account, payment_id) -> Payment:
        self.calls.append(("fetch_payment", account.name, payment_id))
        if self.barrier is not None:
            await self.barrier.wait()
        self._maybe_fail("fetch_payment")
        if payment_id not in self.payments:
            raise RazorpayError("not_found")
        return self.payments[payment_id]

    async def order_payments(self, account, order_id) -> list[Payment]:
        self.calls.append(("order_payments", account.name, order_id))
        self._maybe_fail("order_payments")
        return list(self.order_payment_lists.get(order_id, []))

    async def evidence(self, account, path: str) -> tuple[dict, str, str | None]:
        """RazorpayClient.evidence (the recovery CLI's three GETs): the scripted answer, sha256 of its bytes, a
        request id. An order's status is 'paid' once one of its payments is captured."""
        self.calls.append(("evidence", account.name, path))
        self._maybe_fail("evidence")
        parts = path.strip("/").split("/")
        if parts[0] == "payments":
            p = self.payments.get(parts[1])
            if p is None:
                raise RazorpayError("not_found")
            data = {"id": p.id, "entity": "payment", "order_id": p.order_id, "status": p.status,
                    "captured": p.status == "captured", "amount": p.amount, "currency": p.currency,
                    "amount_refunded": self.refunded.get(p.id, 0),
                    "refund_status": {0: None, p.amount: "full"}.get(self.refunded.get(p.id, 0), "partial"),
                    "email": PAYER_EMAIL}
        elif len(parts) == 3:
            data = {"entity": "collection", "items": [
                {"id": p.id, "status": p.status, "amount": p.amount, "currency": p.currency, "order_id": p.order_id}
                for p in self.order_payment_lists.get(parts[1], [])]}
        else:
            listed = self.order_payment_lists.get(parts[1], [])
            order = next((o for o in self.orders if o["id"] == parts[1]), None)
            captured = [p for p in listed if p.status == "captured"]
            data = {"id": parts[1], "entity": "order",
                    "amount": order["amount"] if order else (listed[0].amount if listed else 0),
                    "currency": order["currency"] if order else (listed[0].currency if listed else "INR"),
                    "status": "paid" if captured else "attempted" if listed else "created",
                    "amount_paid": sum(p.amount for p in captured)}
        raw = json.dumps(data, sort_keys=True).encode()
        return data, hashlib.sha256(raw).hexdigest(), "req_TEST" + secrets.token_hex(4)

    async def probe(self, account) -> str:
        self.calls.append(("probe", account.name))
        return self.probe_result

    def count(self, op: str) -> int:
        return sum(1 for c in self.calls if c[0] == op)

    def captured(self, order_id: str, amount: int, currency: str = "INR", status: str = "captured",
                 payment_id: str | None = None) -> Payment:
        payment = Payment(payment_id or f"pay_TEST{secrets.token_hex(5)}", order_id, status, amount, currency)
        self.payments[payment.id] = payment
        self.order_payment_lists.setdefault(order_id, []).append(payment)
        return payment
