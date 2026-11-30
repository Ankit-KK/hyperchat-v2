"""C1: provider-initiated dispute and refund evidence (migration 0029). Record only: nothing here changes a donation,
a donor total, a goal, the leaderboard or stats, starts a refund or calls Razorpay.

The webhook route has already checked the HMAC signature against every configured account, parsed the JSON and
normalised the event id before an event reaches `record`. Then:
  1. parse   the dispute / refund entity (ids, enums, amounts and times only; never the payload, the payer's
             contact details or card data). An unusable payment id or reference is `no_order`, as for payments.
  2. match   the donation whose completing payment this is (`payment`), else the donation of the payment's Razorpay
             order (`order`: another payment of that order, e.g. a duplicate capture), else none (`none`).
  3. account a matched donation's account must be one that signed the body, or the event is `account_mismatch`
             and no evidence row is written (another account's event is never stored against our donation).
  4. record  the webhook event and the evidence row in ONE transaction; a repeated event id records nothing.

The effective state per dispute / refund is computed by the payment_integrity_current view, never stored.
"""

import logging
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from app.payments import rules
from app.public import pricing
from app.payments.razorpay import ORDER_ID, PAYMENT_ID
from app.security.audit import security_event

log = logging.getLogger("hyperchat.payments")

# event -> the status the event implies (used when the entity's own status is missing or unknown)
DISPUTE_EVENTS = {"payment.dispute.created": "open", "payment.dispute.under_review": "under_review",
                  "payment.dispute.action_required": "action_required", "payment.dispute.won": "won",
                  "payment.dispute.lost": "lost", "payment.dispute.closed": "closed"}
REFUND_EVENTS = {"refund.created": "pending", "refund.processed": "processed", "refund.failed": "failed"}
INTEGRITY_EVENTS = frozenset(DISPUTE_EVENTS) | frozenset(REFUND_EVENTS)
DISPUTE_STATUSES = frozenset(DISPUTE_EVENTS.values())
REFUND_STATUSES = frozenset(REFUND_EVENTS.values())
PHASES = frozenset({"fraud", "retrieval", "chargeback", "pre_arbitration", "arbitration"})
# \Z, never $ (which also matches before a trailing "\n"): the same strict anchors as migration 0052's SQL parser
_REF = {"dispute": re.compile(r"^disp_[A-Za-z0-9]{1,40}\Z"), "refund": re.compile(r"^rfnd_[A-Za-z0-9]{1,40}\Z")}
_REASON = re.compile(r"^[A-Za-z0-9_.:-]{1,100}\Z")
_CURRENCY = re.compile(r"^[A-Z]{3}\Z")
_EPOCH_MAX = 4_102_444_800  # 2100-01-01: anything later is not a real provider time


@dataclass(frozen=True)
class Evidence:
    """One parsed dispute / refund event. `complete` is False when a field we rely on is missing or unusable."""
    kind: str
    event_type: str
    provider_ref: str
    payment_id: str
    order_id: str | None
    phase: str | None
    status: str
    amount_paise: int | None
    currency: str | None
    amount_deducted_paise: int | None
    reason_code: str | None
    respond_by: datetime | None
    provider_event_at: datetime | None
    complete: bool
    # PAY-15 stage 5b (D9): the payment's cumulative refunded amount at this event (Razorpay's payment snapshot), or
    # None when it is not this payment's, not usable or not in the evidence currency. Diagnostic only: it never
    # changes `complete`, consistency, matching, the outcome or any money (payment-integrity-report reads it).
    payment_amount_refunded_paise: int | None = None


def _node(payload, *keys):
    for key in keys:
        payload = payload.get(key) if isinstance(payload, dict) else None
    return payload


def _paise(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _epoch(value) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < _EPOCH_MAX:
        return None
    return datetime.fromtimestamp(value, UTC)


def _refund_snapshot(payload: dict, payment_id: str, currency: str | None) -> int | None:
    """payload.payment.entity.amount_refunded, only when the payment entity is the evidence's own payment
    (id == payment_id), its amount is a positive integer, the refunded amount an integer 0..amount, and its currency
    one of the supported (2-decimal) currencies equal to the evidence currency. Anything else: None, never 0."""
    payment = _node(payload, "payload", "payment", "entity")
    if not isinstance(payment, dict) or payment.get("id") != payment_id:
        return None
    amount, refunded, own = _paise(payment.get("amount")), _paise(payment.get("amount_refunded")), payment.get("currency")
    if amount is None or amount <= 0 or refunded is None or refunded > amount:
        return None
    if not (isinstance(own, str) and own in pricing.EXCHANGE_RATES_TO_INR and currency is not None and own == currency):
        return None
    return refunded


def parse(event_type: str, payload: dict) -> Evidence | None:
    """The evidence of one integrity event, or None when its payment id or provider reference is unusable."""
    kind = "dispute" if event_type in DISPUTE_EVENTS else "refund" if event_type in REFUND_EVENTS else None
    if kind is None:
        return None
    entity = _node(payload, "payload", kind, "entity")
    if not isinstance(entity, dict):
        return None
    ref, payment_id = entity.get("id"), entity.get("payment_id")
    if not (isinstance(ref, str) and _REF[kind].match(ref) and isinstance(payment_id, str)
            and PAYMENT_ID.match(payment_id)):
        return None
    order_id = _node(payload, "payload", "payment", "entity", "order_id")
    order_id = order_id if isinstance(order_id, str) and ORDER_ID.match(order_id) else None
    implied = (DISPUTE_EVENTS if kind == "dispute" else REFUND_EVENTS)[event_type]
    allowed = DISPUTE_STATUSES if kind == "dispute" else REFUND_STATUSES
    # only strings are looked up: a list or object there would raise TypeError (unhashable) and answer 500
    given = entity.get("status") if isinstance(entity.get("status"), str) else None
    status = given if given in allowed else implied
    phase = entity.get("phase") if kind == "dispute" and isinstance(entity.get("phase"), str) and entity.get(
        "phase") in PHASES else None
    currency = entity.get("currency") if isinstance(entity.get("currency"), str) and _CURRENCY.match(
        entity["currency"]) else None
    reason = entity.get("reason_code") if isinstance(entity.get("reason_code"), str) and _REASON.match(
        entity["reason_code"]) else None
    amount = _paise(entity.get("amount"))
    deducted = _paise(entity.get("amount_deducted")) if kind == "dispute" else None
    complete = (given in allowed and amount is not None and currency is not None
                and (kind == "refund" or phase is not None))
    return Evidence(kind, event_type, ref, payment_id, order_id, phase, status, amount, currency, deducted, reason,
                    _epoch(entity.get("respond_by")) if kind == "dispute" else None, _epoch(payload.get("created_at")),
                    complete, payment_amount_refunded_paise=_refund_snapshot(payload, payment_id, currency))


def consistent(evidence: Evidence, donation: dict | None) -> bool:
    """Complete, and (for a matched donation) its currency, a paid donation and an amount within the payment."""
    if not evidence.complete:
        return False
    if donation is None:
        return True
    try:
        donation_paise = rules.subunits(Decimal(str(donation["amount"])))
    except (InvalidOperation, TypeError, ValueError):
        return False
    return (donation["payment_status"] == "success" and evidence.currency == donation["currency"]
            and evidence.amount_paise <= donation_paise)


async def record(repo, event, evidence: Evidence | None, signed_by: list[str]) -> str:
    """Record one signed integrity event. Returns the outcome (or "duplicate")."""
    if evidence is None:
        return "no_order" if await repo.record_event(event, "no_order") else "duplicate"
    donation, match_type = await repo.integrity_target(evidence.payment_id, evidence.order_id)
    if donation is not None and donation["account"] not in signed_by:  # never another account's evidence
        security_event("webhook_rejected", reason="account_mismatch", order_id=donation["order_id"],
                       account=signed_by[0])
        return "account_mismatch" if await repo.record_event(event, "account_mismatch", donation["id"]) else "duplicate"
    account = donation["account"] if donation is not None else signed_by[0]
    ok = consistent(evidence, donation)
    outcome = "integrity_unknown_payment" if donation is None else "integrity_recorded" if ok else "integrity_mismatch"
    if not await repo.record_integrity(replace(event, account=account), outcome, evidence,
                                       donation["id"] if donation else None, match_type, ok):
        return "duplicate"
    # ids and codes only (security_event drops anything else): never names, amounts or the payload
    security_event("payment_integrity_mismatch" if outcome == "integrity_mismatch" else "payment_integrity_event",
                   reason=f"{evidence.event_type}:{match_type}", status=evidence.status,
                   order_id=donation["order_id"] if donation else None, account=account)
    return outcome


# ── the operator report (payment-integrity-report CLI and GET /api/v1/admin/payments/integrity) ──

ATTENTION_STATES = frozenset({"open", "under_review", "action_required", "lost", "pending", "processed", "failed"})


def _plain(row: dict) -> dict:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in row.items()}


def report(rows: list[dict], state: dict, snaps: dict) -> dict:
    """The integrity_report / accounting_report / refund_snapshot_report rows as one JSON-ready report, with the
    per-item `attention` rule (open or lost disputes, refunds, mismatches, conflicts, unmatched payments, holds)."""
    items = [_plain(row) for row in rows]
    for item in items:
        # PAY-15 stage 5 (D6): the evidence's donation's accounting state (None: never evaluated)
        applied, hold, flags = (item.pop(k) for k in ("applied_reversed_paise", "accounting_hold", "accounting_flags"))
        item["accounting"] = None if applied is None else {"applied_reversed_paise": applied, "hold": hold,
                                                           "flags": flags}
        item["attention"] = (item["status"] in ATTENTION_STATES or not item["all_consistent"] or item["conflicting"]
                             or item["match_type"] != "payment" or hold is not None)
    accounting = {k: [_plain(r) for r in v] for k, v in state.items()}
    accounting["counts"] = {k: len(v) for k, v in state.items()}
    # PAY-15 stage 5b (D9): consistent and no_snapshot are counted only, the other categories listed
    refund_snapshots = {k: [_plain(r) for r in snaps[k]]
                        for k in ("missing_refund_evidence", "pending_refunds", "snapshot_behind")}
    refund_snapshots["counts"] = {k: len(v) for k, v in snaps.items()}
    return {"items": items, "total": len(items), "attention": sum(item["attention"] for item in items),
            "accounting": accounting, "refund_snapshots": refund_snapshots}


def needs_attention(summary: dict) -> bool:
    """The CLI's exit-1 rule: an item needs attention, a donation is held, Razorpay reports unrecorded refunds, or
    money was captured with no V2 donation and is not yet marked resolved (refunded)."""
    return bool(summary["attention"] or summary["accounting"]["held"]
                or summary["refund_snapshots"]["missing_refund_evidence"]
                or summary.get("captured_without_donation"))
