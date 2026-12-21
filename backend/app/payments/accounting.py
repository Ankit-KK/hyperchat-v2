"""PAY-15 (D17): the read-only reversal evaluator. Pure: no I/O, no writes, no money moved.

Given one donation and the CURRENT state of its dispute / refund evidence (rows of the payment_integrity_current view,
migration 0029), decide how much of its captured payment is reversed, in the payment's smallest unit, or that the
evidence is ambiguous and must be held. Later PAY-15 stages apply the result; this module only computes it.

Rules (design: PAY-15 accounting plan sections 14.4 and 15, decisions PAY15-D2 to D4 and D8):
  * Attribution is checked here, from the trusted ids every evidence row carries (0029: provider_payment_id NOT NULL,
    donation_id), not from the stored match_type: a row counts only when its donation_id is this donation AND its
    provider_payment_id is the donation's completing payment (donations.provider_payment_id). match_type was decided
    when the evidence arrived, so evidence that arrived before the capture is stored as 'order' and still counts once
    the capture is known; evidence of another payment of the order (a duplicate capture) never counts. A row for
    another donation, or claiming match_type 'payment' for another payment, is a caller or data error: held.
  * A counted row needs a valid provider reference for its kind (disp_… / rfnd_…, as 0029's CHECK); rows are keyed by
    (kind, provider_ref).
  * Imported donations (legacy_source_table set) are never reversed automatically (D8): reported only.
  * An unpaid donation has nothing to reverse yet (evidence may arrive before the capture; it is evaluated again).
  * R = sum of refunds whose current status is 'processed'; L = sum of amount_deducted over disputes whose current
    status is 'lost'. open / under_review / action_required / won / closed and pending / failed refunds count 0.
  * Only R, or only L: that amount. Both: max(R, L), never R + L (an accepted dispute may also refund the customer),
    flagged F-BOTH.
  * Holds (no clear amount; the caller keeps the reversal it already applied): H-CONFLICT (a conflicting dispute,
    two different current rows for one (kind, reference), a row that fails attribution, a missing or invalid
    reference, a kind / status / phase or a counted amount that cannot be read), H-CURRENCY (a counted refund or dispute in another currency, any counted dispute on a non-INR Razorpay donation (OD-1: a
    Stripe lost dispute is in the charge currency and is held as H-DISPUTE-MODE while Stripe is refunds-only), a
    donation currency outside the supported eight), H-NO-DEDUCTION (a lost dispute without a deducted amount),
    H-OVER-REFUND (R or L above the captured amount), H-BOTH (a Stripe donation with both a counted refund and a
    counted lost dispute: OD-11 (a), released only by the owner's resolve-both). With several, the first in that
    order is reported.
The evaluation depends only on the set of current rows: their order and exact repeats change nothing.

Stripe (Stripe reversals stage A; owner 2026-12-02, narrowed 2026-12-04): a donation whose completing payment is a
Stripe PaymentIntent (pi_..., set only by public.stripe_webhook_receive) takes Stripe's reference formats, and any
`conflicting` current row of its own (refund or dispute) is H-CONFLICT. It is evaluated under the Stripe dispute mode (OD-2,
gateway_mode; 'hold' until the owner moves it): in hold a current lost dispute is H-DISPUTE-MODE, never applied.
donation_accounting_core enforces the same rule independently.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal

from app.payments import integrity, rules, stripe_integrity
from app.public import pricing

HOLDS = ("H-CONFLICT", "H-CURRENCY", "H-NO-DEDUCTION", "H-OVER-REFUND", "H-BOTH")  # reporting priority
PHASES = integrity.PHASES


@dataclass(frozen=True)
class Evaluation:
    reversed_paise: int | None   # None while held: no clear amount (the applied reversal stays frozen)
    hold: str | None             # one of HOLDS, or None
    flags: frozenset[str]        # F-BOTH, F-OPEN, REPORT-IMPORTED


CLEAR_NOTHING = Evaluation(0, None, frozenset())


def stripe_payment(payment_id) -> bool:
    """The completing payment is a Stripe PaymentIntent (donation_accounting_core's `d.provider_payment_id ~ '^pi_'`)."""
    return isinstance(payment_id, str) and payment_id.startswith("pi_")


def captured_paise(donation: Mapping) -> int:
    return rules.subunits(Decimal(str(donation["amount"])))


def reversed_inr(donation: Mapping, reversed_paise: int) -> Decimal:
    """D4: the INR value of a reversal, pro rata of the donation's stored amount_inr, rounded down to the paisa and
    capped at amount_inr. Computed on the cumulative reversal, never per event."""
    amount_inr_paise, captured = rules.subunits(Decimal(str(donation["amount_inr"]))), captured_paise(donation)
    if captured <= 0:
        return Decimal("0.00")
    paise = min(amount_inr_paise, amount_inr_paise * min(max(reversed_paise, 0), captured) // captured)
    return Decimal(paise) / 100


def _amount(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _same(a, b) -> bool:
    return a is not None and b is not None and str(a) == str(b)


def evaluate(donation: Mapping, evidence: Iterable[Mapping]) -> Evaluation:
    """The reversal of `donation` from its current evidence rows (any order, repeats allowed)."""
    rows = list(evidence)
    if donation.get("legacy_source_table") is not None:
        return Evaluation(0, None, frozenset({"REPORT-IMPORTED"} if rows else ()))
    if donation.get("payment_status") != "success" or not rows:
        return CLEAR_NOTHING

    holds, flags = set(), set()
    payment = donation.get("provider_payment_id")
    stripe = stripe_payment(payment)
    by_ref: dict[tuple, Mapping] = {}
    for row in rows:
        if payment is None or not _same(row.get("donation_id"), donation.get("id")):
            holds.add("H-CONFLICT")  # not this donation's evidence: the caller must never pass it
            continue
        if not _same(row.get("provider_payment_id"), payment):
            if row.get("match_type") == "payment":
                holds.add("H-CONFLICT")  # claims the completing payment but names another one
            continue  # another payment of the order (e.g. a duplicate capture): never this donation's money
        kind, ref = row.get("kind"), row.get("provider_ref")
        formats = stripe_integrity._REF if stripe else integrity._REF
        pattern = formats.get(kind) if isinstance(kind, str) else None
        if pattern is None or not isinstance(ref, str) or not pattern.match(ref):
            holds.add("H-CONFLICT")  # unknown kind, or a missing / empty / wrong-kind reference
            continue
        if row.get("conflicting"):  # the database's core refuses a clear result over any such row too
            holds.add("H-CONFLICT")  # versions that disagree, an unknown Stripe status, or a held reference (9023)
        key, seen = (kind, ref), by_ref.get((kind, ref))
        if seen is not None and tuple(sorted(seen.items())) != tuple(sorted(row.items())):
            holds.add("H-CONFLICT")  # two different "current" states for one dispute / refund
        by_ref.setdefault(key, row)

    currency = donation.get("currency")
    if currency not in pricing.EXCHANGE_RATES_TO_INR:
        holds.add("H-CURRENCY")
    captured = captured_paise(donation)
    refunds = disputes = 0
    for row in by_ref.values():
        kind, status = row.get("kind"), row.get("status")
        if kind == "refund":
            if status not in integrity.REFUND_STATUSES:
                holds.add("H-CONFLICT")
            elif status == "processed":
                amount = _amount(row.get("amount_paise"))
                if amount is None:
                    holds.add("H-CONFLICT")
                else:
                    refunds += amount
                if row.get("currency") != currency:
                    holds.add("H-CURRENCY")
        else:  # dispute (the reference check admitted only the two kinds)
            if status not in integrity.DISPUTE_STATUSES or row.get("phase") not in PHASES or row.get("conflicting"):
                holds.add("H-CONFLICT")
            elif status in ("open", "under_review", "action_required"):
                flags.add("F-OPEN")
            elif status == "lost":
                deducted = _amount(row.get("amount_deducted_paise"))
                if not deducted:
                    holds.add("H-NO-DEDUCTION")
                else:
                    disputes += deducted
                # D4: Razorpay deducts a non-INR dispute at another day's rate; OD-1 (W3 F-2): Stripe deducts it in
                # the charge currency, so only a currency mismatch holds it
                if (not stripe and currency != "INR") or row.get("currency") != currency:
                    holds.add("H-CURRENCY")
    if refunds > captured or disputes > captured:
        holds.add("H-OVER-REFUND")
    if refunds and disputes:
        flags.add("F-BOTH")
        if stripe:  # OD-11 (a): a Stripe dispute may cover the whole charge or only the unrefunded rest; neither
            holds.add("H-BOTH")  # max(R, L) nor R + L is provable, so the owner resolves it (resolve-both)
    hold = next((h for h in HOLDS if h in holds), None)
    if hold is not None:
        return Evaluation(None, hold, frozenset(flags))
    return Evaluation(max(refunds, disputes), None, frozenset(flags))


# ── PAY-15 6a-1 / 6a-2: the dispute mode (migration 0034) and the reporting helpers ─────────────────────────────

DISPUTE_MODE_HOLD = "H-DISPUTE-MODE"  # 0034's refunds-only hold: reported after the four evidence holds


def _counts_for(donation: Mapping, row: Mapping) -> bool:
    """The row is this donation's evidence for its completing payment (the repository's attribution, verbatim)."""
    return (row["donation_id"] == donation["id"] and donation["provider_payment_id"] is not None
            and row["provider_payment_id"] == donation["provider_payment_id"])


def has_lost_dispute(donation: Mapping, rows: Iterable[Mapping]) -> bool:
    """A current lost dispute attributed to this donation and its completing payment."""
    return any(_counts_for(donation, r) and (r["kind"], r["status"]) == ("dispute", "lost") for r in rows)


def gateway_mode(donation: Mapping, dispute_mode: str, stripe_mode: str | None) -> str:
    """OD-2 (W4 C, migration 0085): the dispute mode a donation is evaluated under: its own gateway's. A Stripe
    donation takes payment_accounting_state.stripe_dispute_mode, and 'hold' where the column does not exist yet
    (before 0085 a Stripe donation was refunds-only in either mode); every other donation the global dispute_mode."""
    if stripe_payment(donation.get("provider_payment_id")):
        return stripe_mode or "hold"
    return dispute_mode


def evaluate_in_mode(donation: Mapping, evidence: Iterable[Mapping], mode: str) -> Evaluation:
    """evaluate() under the accounting dispute mode (S6A-D3, refunds-only): in mode 'hold' a clear result is held as
    H-DISPUTE-MODE while a current attributed lost dispute exists (a dispute deduction is never applied
    automatically). Moved unchanged from repository._settle_accounting (stage 6a-2, plan §12); the database's core
    enforces the same rule independently."""
    rows = list(evidence)
    result = evaluate(donation, rows)
    # `mode` is the donation's own gateway mode (gateway_mode, OD-2); the database's core enforces the same
    if mode == "hold" and result.hold is None and has_lost_dispute(donation, rows):
        return Evaluation(None, DISPUTE_MODE_HOLD, result.flags)
    return result


def counted_refs(donation: Mapping, rows: Iterable[Mapping]) -> list[str]:
    """The references a clear result names: every attributed processed refund and lost dispute (0032 checks it)."""
    return sorted(r["provider_ref"] for r in rows if _counts_for(donation, r)
                  and (r["kind"], r["status"]) in (("refund", "processed"), ("dispute", "lost")))


def processed_refunds_paise(donation: Mapping, rows: Iterable[Mapping]) -> int:
    """F-12: Σ attributed processed refunds (current rows): what a held donation would reverse for refunds alone."""
    return sum(_amount(r.get("amount_paise")) or 0 for r in rows
               if _counts_for(donation, r) and (r["kind"], r["status"]) == ("refund", "processed"))


def lost_deductions_paise(donation: Mapping, rows: Iterable[Mapping]) -> int:
    """F-12: Σ attributed lost-dispute deductions (current rows)."""
    return sum(_amount(r.get("amount_deducted_paise")) or 0 for r in rows
               if _counts_for(donation, r) and (r["kind"], r["status"]) == ("dispute", "lost"))
