"""Partner Program item 12 (0106): the correction of a voided agency payment, without a database. The request model needs a
reason and a target; the passkey grant is bound to the correction (method, reference and the corrected record) and to its
own action, so a plain payment grant never fits; nothing in the payment code can move money."""

import asyncio
import re
import uuid
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.routers import agency_invoices as routes
from app.stepup import canonical
from app.stepup.actions import ROUTES

INVOICE = str(uuid.uuid4())
CORRECTED = str(uuid.uuid4())
EVIDENCE = {"transferred_at": None, "documents": [{"kind": "other", "sha256": "ab" * 32, "name": "TEST-ONLY.pdf"}]}
SIGNED = {"method": "bank_transfer", "reference": "UTR0001", "transferred_at": None,
          "documents": [{"kind": "other", "sha256": "ab" * 32}]}
CORRECT_ROUTE = ("POST", "/api/v1/admin/agency-invoices/{invoice_id}/payment/correct")
PAY_ROUTE = ("POST", "/api/v1/admin/agency-invoices/{invoice_id}/payment")


def body(**over):
    return routes.CorrectionIn(**{"corrects_payment_id": CORRECTED, "correction_reason": "recorded with the wrong method",
                                  "paid_on": date.today(), "method": "bank_transfer", "reference": "UTR0001", **EVIDENCE, **over})


def test_a_correction_needs_a_target_and_a_reason_and_nothing_else():
    assert str(body().corrects_payment_id) == CORRECTED
    for missing in ("corrects_payment_id", "correction_reason"):
        fields = {"corrects_payment_id": CORRECTED, "correction_reason": "x", "paid_on": date.today(),
                  "method": "wire", "reference": "R1", **EVIDENCE}
        del fields[missing]
        with pytest.raises(ValidationError):
            routes.CorrectionIn(**fields)
    for bad in ({"correction_reason": ""}, {"correction_reason": "x" * 501}, {"corrects_payment_id": "not-a-uuid"},
                {"reference": " padded "}, {"method": "cash"}, {"unexpected": 1}):
        with pytest.raises(ValidationError):
            body(**bad)


def test_the_correction_is_its_own_step_up_action_with_the_same_purpose_as_a_payment():
    assert ROUTES[CORRECT_ROUTE] == "agency.invoice.payment.correct" and ROUTES[PAY_ROUTE] == "agency.invoice.pay"
    assert ROUTES[CORRECT_ROUTE] != ROUTES[PAY_ROUTE]
    assert canonical.ACTIONS["agency.invoice.payment.correct"] == "action"


class Bound(Exception):
    """Raised by the fake database: the route reached the database call, so the grant was already bound."""


class FakeStepUp:
    def __init__(self):
        self.bound = None

    def bind(self, target, payload):
        self.bound = (target, payload)
        return "grant"


class FakeDb:
    def connection(self):
        raise Bound


def call(route, request_body):
    stepup = FakeStepUp()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(agency_payments_enabled=True), db=FakeDb())), client=None, headers={})
    admin = SimpleNamespace(user=SimpleNamespace(id=str(uuid.uuid4())))
    with pytest.raises(Bound):
        asyncio.run(route(INVOICE, request_body, request, admin, stepup))
    return stepup.bound


def test_the_grant_is_bound_to_the_corrected_record_so_a_pay_grant_cannot_be_used():
    target, payload = call(routes.correct_invoice_payment, body())
    assert target == f"agency-invoice:{INVOICE}"
    today = date.today().isoformat()
    assert payload == {**SIGNED, "paid_on": today, "corrects": CORRECTED}
    other = call(routes.correct_invoice_payment, body(corrects_payment_id=str(uuid.uuid4())))[1]
    assert other != payload  # another corrected record is another approval
    pay_target, pay_payload = call(routes.record_invoice_payment, routes.PaymentIn(
        paid_on=date.fromisoformat(today), method="bank_transfer", reference="UTR0001", **EVIDENCE))
    assert pay_target == target and pay_payload == {**SIGNED, "paid_on": today}


def test_the_routes_answer_503_while_payments_are_switched_off():
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(agency_payments_enabled=False))))
    with pytest.raises(routes.AuthError) as exc:
        asyncio.run(routes.correct_invoice_payment(INVOICE, body(), request, SimpleNamespace(), FakeStepUp()))
    assert exc.value.status == 503


def test_every_refusal_the_database_can_answer_has_a_message():
    versions = Path(__file__).resolve().parents[3] / "database" / "migrations" / "versions"
    answered = set()
    for name in ("0106_agency_invoice_payments.py", "9144_agency_transfer_clearance.py"):
        answered |= set(re.findall(r"'([a-z_]+)'::text, NULL::uuid", (versions / name).read_text(encoding="utf-8")))
    answered |= {"reference_conflict", "already_paid", "invoice_not_approved"}  # what a report found
    answered |= {"reference_other_invoice", "reference_voided", "correction_target_live", "correction_target_invalid",
                 "already_corrected", "correction_required", "correction_not_latest"}  # the triggers' messages too
    assert answered - {"paid", "voided"} <= set(routes._PAYMENT_REFUSALS), answered - set(routes._PAYMENT_REFUSALS)


def test_no_payment_code_can_reach_a_bank_or_a_provider():
    """Voiding and correcting only record what an administrator did: the payment module and its migration import no
    payment provider, payout, HTTP or outbound-mail code."""
    source = Path(routes.__file__).read_text(encoding="utf-8")
    block = source[source.index("# ── admin: agency payment records"):]
    migration = (Path(__file__).resolve().parents[3] / "database" / "migrations" / "versions"
                 / "0106_agency_invoice_payments.py").read_text(encoding="utf-8").lower()
    for word in ("razorpay", "stripe", "httpx", "requests", "smtp", "payout_instruction", "ledger_payout"):
        assert word not in block.lower(), word
        assert word not in migration, word
