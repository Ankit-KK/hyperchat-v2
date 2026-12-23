"""Q92-G5 fakes: what Razorpay's and Stripe's read-only APIs answer about one payment, through the real clients and an
httpx.MockTransport (no network), and the recorded owner who reviews and records it with a passkey. Synthetic data."""

import secrets
from datetime import UTC, datetime
from email.utils import format_datetime

import httpx

from app.payments import lost_reversals
from app.payments.razorpay import ReadOnlyRazorpayClient
from app.payments.stripe import ReadOnlyStripeClient
from tests.stepup.test_mfa_api import ceremony
from tests.stepup.test_sec_a_f_db import GRANT

URL = "/api/v1/admin/payments/lost-reversals"
ACTION = "payment.reversal.record"
REASON = "test: the event is lost, the provider was asked to resend it and cannot"
PAYER = "payer-of-the-fake@example.invalid"  # in the providers' answers; must never leave the reader


class Provider:
    """The answers by path; every request must be a GET without a body. `date`: the Date header (None: now)."""

    def __init__(self, objects: dict, date: str | None = None) -> None:
        self.objects, self.date, self.dates, self.sent = objects, date, [], []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and not request.content
        path = request.url.path.removeprefix("/v1")
        self.sent.append(path)
        date = self.dates.pop(0) if self.dates else self.date
        headers = {"date": format_datetime(datetime.now(UTC), usegmt=True) if date is None else date}
        if path not in self.objects:
            return httpx.Response(404, json={}, headers=headers)
        return httpx.Response(200, json=self.objects[path], headers=headers)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def razorpay_objects(pid: str, order_id: str, refunds=(), disputes=(), *, amount: int = 10000,
                     refunded: int | None = None) -> dict:
    """refunds: (id, status, amount); disputes: (id, status, amount, deducted)."""
    total = sum(a for _, s, a in refunds if s == "processed") if refunded is None else refunded
    items = [{"id": r, "entity": "refund", "payment_id": pid, "amount": a, "currency": "INR", "status": s,
              "notes": {"to": PAYER}} for r, s, a in refunds]
    return {f"/payments/{pid}": {"id": pid, "order_id": order_id, "amount": amount, "currency": "INR", "status":
                                 "captured", "amount_refunded": total, "email": PAYER, "contact": "+910000000000"},
            f"/payments/{pid}/refunds": {"entity": "collection", "count": len(items), "items": items},
            **{f"/disputes/{r}": {"id": r, "entity": "dispute", "payment_id": pid, "amount": a, "currency": "INR",
                                  "status": s, "phase": "chargeback", "amount_deducted": d}
               for r, s, a, d in disputes}}


def stripe_objects(pi: str, session: str, refunds=(), disputes=(), *, amount: int = 10000,
                   refunded: int | None = None) -> dict:
    """refunds: (id, status, amount); disputes: (id, status, amount, withdrawn)."""
    total = sum(a for _, s, a in refunds if s == "succeeded") if refunded is None else refunded
    charge = "ch_TEST" + secrets.token_hex(6)

    def listed(objects: list) -> dict:
        return {"object": "list", "has_more": False, "data": objects}
    return {f"/checkout/sessions/{session}": {"id": session, "object": "checkout.session", "livemode": False,
                                              "payment_intent": pi, "customer_details": {"email": PAYER}},
            f"/payment_intents/{pi}": {"id": pi, "object": "payment_intent", "livemode": False, "latest_charge": charge},
            f"/charges/{charge}": {"id": charge, "object": "charge", "livemode": False, "payment_intent": pi,
                                   "amount_captured": amount, "amount_refunded": total, "currency": "inr",
                                   "billing_details": {"email": PAYER}},
            "/refunds": listed([{"id": r, "object": "refund", "payment_intent": pi, "status": s, "amount": a,
                                 "currency": "inr"} for r, s, a in refunds]),
            "/disputes": listed([{"id": r, "object": "dispute", "livemode": False, "payment_intent": pi, "status": s,
                                  "amount": a, "currency": "inr",
                                  "balance_transactions": [{"amount": -a}] if withdrawn else []}
                                 for r, s, a, withdrawn in disputes])}


class Owner:
    """The recorded owner account, in its own browser with a passkey; `api`: an application with the step-up verifier."""

    def __init__(self, api, session: tuple, monkeypatch) -> None:
        api.app_state.payments.repo.accounting = True  # injected: the setting itself refuses to be enabled
        self.api, (self.b, self.h, self.auth, self.uid) = api, session
        self.provider = Provider({})
        monkeypatch.setattr(lost_reversals, "ReadOnlyRazorpayClient",
                            lambda: ReadOnlyRazorpayClient(transport=self.provider.transport))
        monkeypatch.setattr(lost_reversals, "ReadOnlyStripeClient",
                            lambda key: ReadOnlyStripeClient(key, transport=self.provider.transport))
        monkeypatch.setattr(lost_reversals, "credential", lambda name: "rk_test_" + "TESTONLY" + "0" * 24)

    def review(self, did: str):
        return self.b.get(f"{URL}/{did}", headers=self.h)

    def approve(self, did: str, seen: dict, reason: str = REASON, by: tuple | None = None) -> str:
        """A passkey grant for exactly the reviewed evidence."""
        b, h, auth = by or (self.b, self.h, self.auth)
        evidence = seen["evidence"]
        return ceremony(b, h, auth, ACTION, f"donation:{did}", {
            "evidence": seen["digest"], "payment": evidence["payment_id"], "reason": reason,
            "references": len(evidence["items"])})["grant_id"]

    def post(self, did: str, seen: dict, grant: str | None, reason: str = REASON, by: tuple | None = None):
        b, h, _ = by or (self.b, self.h, self.auth)
        return b.post(f"{URL}/{did}", json={"digest": seen["digest"], "reason": reason},
                      headers={**h, **({GRANT: grant} if grant else {})})

    def record(self, did: str):
        """Review, approve and record what the provider answers now."""
        r = self.review(did)
        assert r.status_code == 200, r.text
        return self.post(did, r.json(), self.approve(did, r.json()))
