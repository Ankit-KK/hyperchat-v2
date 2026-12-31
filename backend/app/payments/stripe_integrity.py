"""Stripe refund and dispute evidence (reversals plan 03 §3.1): the Python twin of public.stripe_integrity_parse.

The receive definer (public.stripe_webhook_receive) is the only writer of evidence; it parses the signed raw body with
the SQL parser. This module is the field-for-field Python producer the golden corpus checks the SQL against, as
app.payments.integrity is for Razorpay. Ids, enums, amounts, counts and times only: never the payload, the cardholder
or the dispute's evidence fields.

Stripe facts (docs.stripe.com, read 2026-12-01; reversals plan 02): every id prefix below is UNCONFIRMED as a rule
(sandbox gate S-1) and is checked as a prefix plus a generous [A-Za-z0-9_] charset, as migration 0058 does. The
balance-transaction list of a dispute is read for the SIGN of each entry's integer amount only (its amounts are in the
settlement currency, 02 §2.4); its shape is UNCONFIRMED (gate S-2): anything else counts as unreadable (None).

Normalisation into PAY-15's vocabulary (02 §6): refund pending / requires_action -> pending, succeeded -> processed,
failed / canceled -> failed; dispute warning_* -> phase retrieval, needs_response / under_review -> chargeback,
appeal_* -> pre_arbitration, won / lost -> chargeback, warning_closed / prevented -> retrieval closed. An unknown
status keeps its raw value in provider_status and is never complete (the current-state view holds it).
"""

import re
from dataclasses import dataclass

REFUND_EVENTS = frozenset({"refund.created", "refund.updated", "refund.failed"})
DISPUTE_EVENTS = frozenset({"charge.dispute.created", "charge.dispute.updated", "charge.dispute.closed",
                            "charge.dispute.funds_withdrawn", "charge.dispute.funds_reinstated"})
EVENTS = REFUND_EVENTS | DISPUTE_EVENTS

REFUND_STATUS = {"pending": "pending", "requires_action": "pending", "succeeded": "processed",
                 "failed": "failed", "canceled": "failed"}
# raw dispute status -> (phase, normalised status)
DISPUTE_STATUS = {
    "warning_needs_response": ("retrieval", "action_required"),
    "warning_under_review": ("retrieval", "under_review"),
    "warning_closed": ("retrieval", "closed"),
    "prevented": ("retrieval", "closed"),
    "needs_response": ("chargeback", "action_required"),
    "under_review": ("chargeback", "under_review"),
    "won": ("chargeback", "won"),
    "lost": ("chargeback", "lost"),
    "appeal_needs_response": ("pre_arbitration", "action_required"),
    "appeal_under_review": ("pre_arbitration", "under_review"),
}

# \Z, never $ (the strict anchors of every SQL parser)
_REF = {"refund": re.compile(r"^(re|pyr)_[A-Za-z0-9_]{1,250}\Z"),
        "dispute": re.compile(r"^(du|dp)_[A-Za-z0-9_]{1,250}\Z")}
PAYMENT_INTENT = re.compile(r"^pi_[A-Za-z0-9_]{1,250}\Z")
CHARGE = re.compile(r"^(ch|py)_[A-Za-z0-9_]{1,250}\Z")
_STATUS = re.compile(r"^[a-z_]{1,40}\Z")
_CURRENCY = re.compile(r"^[a-z]{3}\Z")
_REASON = re.compile(r"^[A-Za-z0-9_.:-]{1,100}\Z")
_EPOCH_MAX = 4_102_444_800  # 2100-01-01, as app.payments.integrity
_INT_MAX = 10 ** 18  # the SQL parser reads at most 18 digits (0058's _int)


@dataclass(frozen=True)
class Evidence:
    kind: str                     # refund | dispute
    event_type: str
    provider_ref: str
    payment_id: str               # the PaymentIntent (donations.provider_payment_id of a Stripe donation)
    charge_id: str | None
    provider_status: str | None   # Stripe's raw status (charset-checked), None when absent or unreadable
    status: str                   # PAY-15 vocabulary
    phase: str | None             # disputes only
    amount: int | None            # charge-currency minor units
    currency: str | None          # upper case
    bt_withdrawals: int | None    # disputes: negative balance-transaction entries (None: unreadable)
    bt_reinstatements: int | None
    reason_code: str | None
    respond_by: int | None        # epoch seconds
    provider_event_at: int | None
    complete: bool


def _int(value) -> int | None:
    """A JSON integer (never a bool, a float or a string), as the SQL parser's integer-token rule."""
    return value if type(value) is int and -_INT_MAX < value < _INT_MAX else None


def _str(value, pattern: re.Pattern) -> str | None:
    return value if isinstance(value, str) and pattern.match(value) else None


def _epoch(value) -> int | None:
    v = _int(value)
    return v if v is not None and 0 < v < _EPOCH_MAX else None


def balance_counts(value) -> tuple[int | None, int | None]:
    """(negative entries, positive entries) of a dispute's balance_transactions; (None, None) when the field is not an
    array of objects each carrying a non-zero integer amount."""
    if not isinstance(value, list):
        return None, None
    neg = pos = 0
    for entry in value:
        amount = _int(entry.get("amount")) if isinstance(entry, dict) else None
        if amount is None or amount == 0:
            return None, None
        neg, pos = (neg + 1, pos) if amount < 0 else (neg, pos + 1)
    return neg, pos


def deducted(dispute: dict) -> int | None:
    """What a listed dispute has taken from the balance, by 0071's rule: its amount while more entries withdraw than
    reinstate, else 0; None when the entries are not readable."""
    withdrawals, reinstatements = balance_counts(dispute.get("balance_transactions"))
    return None if withdrawals is None else dispute["amount"] if withdrawals > reinstatements else 0


def parse(payload) -> Evidence | None:
    """The evidence of one signed Stripe refund or dispute event, or None when it is not one or names no usable
    reference or PaymentIntent (the definer records such an event as no_order, as Razorpay's parser does)."""
    if not isinstance(payload, dict):
        return None
    event_type = payload.get("type")
    if not isinstance(event_type, str):  # a list or object there would raise TypeError (unhashable)
        return None
    if event_type in REFUND_EVENTS:
        kind = "refund"
    elif event_type in DISPUTE_EVENTS:
        kind = "dispute"
    else:
        return None
    data = payload.get("data")
    obj = data.get("object") if isinstance(data, dict) else None
    if not isinstance(obj, dict) or obj.get("object") != kind:
        return None
    ref, payment = _str(obj.get("id"), _REF[kind]), _str(obj.get("payment_intent"), PAYMENT_INTENT)
    if ref is None or payment is None:
        return None
    raw = _str(obj.get("status"), _STATUS)
    if kind == "refund":
        status, phase, known = REFUND_STATUS.get(raw, "pending"), None, raw in REFUND_STATUS
        withdrawals = reinstatements = None
    else:
        phase, status = DISPUTE_STATUS.get(raw, ("chargeback", "open"))
        known = raw in DISPUTE_STATUS
        withdrawals, reinstatements = balance_counts(obj.get("balance_transactions"))
    amount = _int(obj.get("amount"))
    amount = amount if amount is not None and amount >= 0 else None
    currency = _str(obj.get("currency"), _CURRENCY)
    details = obj.get("evidence_details") if kind == "dispute" else None
    complete = (known and amount is not None and currency is not None
                and (kind == "refund" or withdrawals is not None))
    return Evidence(
        kind=kind, event_type=event_type, provider_ref=ref, payment_id=payment,
        charge_id=_str(obj.get("charge"), CHARGE), provider_status=raw, status=status, phase=phase,
        amount=amount, currency=currency.upper() if currency else None,
        bt_withdrawals=withdrawals, bt_reinstatements=reinstatements,
        reason_code=_str(obj.get("reason"), _REASON),
        respond_by=_epoch(details.get("due_by")) if isinstance(details, dict) else None,
        provider_event_at=_epoch(payload.get("created")), complete=complete)


CHARGE_SNAPSHOT_EVENT = "charge.refunded"  # W4 C (0085): the charge's cumulative refund snapshot


def parse_charge(payload) -> dict | None:
    """W4 C (migration 0085): the cumulative refund snapshot of a signed `charge.refunded` event, or None (the SQL
    twin is public.stripe_charge_parse). Reconciliation only, never a money input: it lets the monitor see a refund
    whose own refund events never arrived."""
    if not isinstance(payload, dict) or payload.get("type") != CHARGE_SNAPSHOT_EVENT:
        return None
    data = payload.get("data")
    obj = data.get("object") if isinstance(data, dict) else None
    if not isinstance(obj, dict) or obj.get("object") != "charge":
        return None
    charge, payment = _str(obj.get("id"), CHARGE), _str(obj.get("payment_intent"), PAYMENT_INTENT)
    captured, refunded = _int(obj.get("amount_captured")), _int(obj.get("amount_refunded"))
    currency = _str(obj.get("currency"), _CURRENCY)
    if charge is None or payment is None or currency is None or captured is None or refunded is None \
            or not 0 <= refunded <= captured:
        return None
    return {"charge_id": charge, "payment_id": payment, "amount_captured": captured, "amount_refunded": refunded,
            "currency": currency.upper(), "provider_event_at": _epoch(payload.get("created"))}
