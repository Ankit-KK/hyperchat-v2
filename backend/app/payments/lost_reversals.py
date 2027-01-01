"""Q92-G5: the owner records a refund or dispute whose signed event can no longer be delivered (migration 0157).

The server reads the payment, every refund and its disputes from the provider with a read-only client, the owner reviews
them (GET), and approves the hash of exactly that evidence with a passkey (POST). The POST reads everything again; a
different hash is refused. What is stored comes from the monitor's own finding, which the definer
payment_owner_reversal_record compares with this reading: two sources, or nothing. The donation is then settled in the
same transaction, as a signed event would. No payer data, payment method or raw answer is kept, returned or logged.
"""

import hashlib
import uuid
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

import psycopg
from fastapi import APIRouter, Depends, Request
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.service import AuthError
from app.payments import accounting, stripe_integrity
from app.payments.accounts import key_mode
from app.payments.razorpay import ReadOnlyRazorpayClient, RazorpayError, parse_payment, parse_reversal
from app.payments.repository import V2_PROVENANCE
from app.payments.stripe import (ReadOnlyStripeClient, StripeError, credential, expected_mode, restricted_key)
from app.payments.stripe_monitor import reconciler_items
from app.security.audit import security_event
from app.stepup.actions import StepUp, step_up
from app.stepup.grants import StepUpRequired, consume

router = APIRouter(prefix="/payments/lost-reversals")  # under app.routers.admin
ACTION = "payment.reversal.record"
STRIPE_CREDENTIAL = "stripe-evidence-key"  # rk_, Read on Checkout Sessions, PaymentIntents, Charges / Refunds, Disputes
PAGE = 100  # shortcut: one page per list; a payment with 100 or more refunds is refused, page when one exists
HEAD = ("provider", "account", "mode", "payment_id", "order_id", "amount", "currency", "refunded")
ITEM = ("kind", "provider_ref", "status", "phase", "amount", "currency", "deducted")

REFUSALS = {  # the definer's results and this module's own
    "bad_request": (400, "The request is malformed"),
    "reason_required": (400, "A reason of 20 to 500 characters is required"),
    "not_found": (404, "Payment not found"),
    "not_paid": (409, "Only a completed payment taken by this platform can have a refund or dispute recorded"),
    "step_up_required": (403, "Approve this action with your passkey"),
    "not_authorized": (403, "Your session has ended: sign in and approve this again"),
    "not_owner": (403, "Only the recorded owner account records a refund or dispute"),
    "owner_unset": (409, "The owner has not recorded the owner account yet"),
    "owner_inactive": (409, "The recorded owner account is missing, disabled or no longer an administrator"),
    "evidence_changed": (409, "The provider's answer is not the one you reviewed: review it again"),
    "payment_mismatch": (409, "The provider's payment does not match this one"),
    "provider_time": (409, "The provider's clock could not be used: try again"),
    "not_understood": (409, "The provider shows a state this platform does not know: it stays blocked"),
    "finding_differs": (409, "The payment monitor saw a different state: wait for its next run and review again"),
    "finding_missing": (409, "The payment monitor has not seen this refund or dispute yet: wait for its next run"),
    "refund_total": (409, "The refunds do not add up to the provider's refunded total"),
    "nothing_to_record": (409, "Every refund and dispute of this payment is already recorded"),
    "still_open": (409, "Another refund or dispute of this payment is still open"),
    "too_many": (409, "This payment has too many refunds or disputes to record here"),
    "key_missing": (409, "The read-only provider key is missing or of the wrong mode"),
    "provider_unavailable": (502, "The payment provider did not answer as expected: try again"),
    "busy": (503, "A payment update is in progress: try again in a moment"),
}


class Refused(Exception):
    """A code of REFUSALS."""


def digest(evidence: dict) -> str:
    """The hash the owner approves; payment_owner_reversal_record recomputes it from the same lines."""
    line = lambda d, keys: "|".join("-" if d.get(k) is None else str(d[k]) for k in keys)  # noqa: E731
    items = sorted(evidence["items"], key=lambda i: i["provider_ref"])
    return hashlib.sha256("\n".join([line(evidence, HEAD), *(line(i, ITEM) for i in items)]).encode()).hexdigest()


class _Times:
    """The earliest `Date` header of a set of answers: the time the evidence is valid from (the provider's clock)."""

    def __init__(self) -> None:
        self.earliest: datetime | None = None

    def add(self, date: str | None) -> None:
        try:
            at = parsedate_to_datetime(date or "")
        except ValueError:
            raise Refused("provider_time") from None
        if at.utcoffset() != timedelta(0):  # not GMT, or no zone
            raise Refused("provider_time")
        self.earliest = min(self.earliest or at, at)


async def read_razorpay(client, account, donation: dict, disputes) -> tuple[dict, datetime]:
    times = _Times()

    def timed(answer: tuple[dict, str | None]) -> dict:
        data, date = answer
        times.add(date)
        return data

    pid = donation["provider_payment_id"]
    data = timed(await client.dated_payment(account, pid))
    payment, refunded = parse_payment(data), data.get("amount_refunded")
    refunds = timed(await client.dated_refunds(account, pid, PAGE)).get("items")
    if type(refunded) is not int or refunded < 0 or not isinstance(refunds, list):
        raise Refused("provider_unavailable")
    if len(refunds) >= PAGE:
        raise Refused("too_many")
    items = [parse_reversal("refunds", r) for r in refunds]
    items += [parse_reversal("disputes", timed(await client.dated_dispute(account, ref))) for ref in disputes]
    return _evidence(donation, key_mode(account.key_id), payment.id, payment.order_id, payment.amount, payment.currency,
                     refunded, items), times.earliest


async def read_stripe(client, mode: str, donation: dict) -> tuple[dict, datetime]:
    times = _Times()

    def checked(answer: tuple[dict, str | None], kind: str) -> dict:
        data, date = answer
        times.add(date)
        if data.get("object") != kind or data.get("livemode") not in (None, mode == "live"):
            raise Refused("payment_mismatch" if data.get("object") == kind else "provider_unavailable")
        return data

    def listed(answer: tuple[dict, str | None]) -> list:
        data = checked(answer, "list")
        if not isinstance(data.get("data"), list) or data.get("has_more") is not False:
            raise Refused("too_many" if data.get("has_more") is True else "provider_unavailable")
        return data["data"]

    pid, session_id = donation["provider_payment_id"], donation["provider_order_id"]
    session = checked(await client.dated_session(session_id), "checkout.session")
    intent = checked(await client.dated_intent(pid), "payment_intent")
    charge = checked(await client.dated_charge(intent.get("latest_charge")), "charge")
    if (session.get("id"), session.get("payment_intent"), intent.get("id"), charge.get("payment_intent")) != (
            session_id, pid, pid, pid):
        raise Refused("payment_mismatch")
    refunded, currency = charge.get("amount_refunded"), charge.get("currency")
    if type(refunded) is not int or type(charge.get("amount_captured")) is not int or not isinstance(currency, str):
        raise Refused("provider_unavailable")
    items, skipped = reconciler_items(listed(await client.dated_refunds(pid, PAGE)),
                                      listed(await client.dated_disputes(pid, PAGE)), mode)
    if skipped:
        raise Refused("provider_unavailable")
    items = [{**i, "phase": None, "currency": i["currency"].upper()} for i in items]
    return _evidence(donation, mode, pid, session_id, charge["amount_captured"], currency.upper(), refunded,
                     items), times.earliest


def _evidence(donation: dict, mode: str, payment, order, amount, currency, refunded, items: list) -> dict:
    if any(i["payment_id"] != donation["provider_payment_id"] for i in items):
        raise Refused("payment_mismatch")
    return {"provider": donation["provider"], "account": donation["payment_account"], "mode": mode, "payment_id": payment,
            "order_id": order, "amount": amount, "currency": currency, "refunded": refunded,
            "items": [{k: i.get(k) for k in ITEM} for i in items]}


async def read(service, settings, donation: dict, disputes) -> tuple[dict, datetime]:
    """(the evidence, the time it is valid from) of a payment, from the provider with a read-only client."""
    mode = expected_mode(settings.app_env)
    try:
        if donation["provider"] == "stripe":
            key = restricted_key(credential(STRIPE_CREDENTIAL), mode)
            if key is None:
                raise Refused("key_missing")
            return await read_stripe(ReadOnlyStripeClient(key), mode, donation)
        account = service.accounts.for_payments(donation["payment_account"])
        if account is None or key_mode(account.key_id) != mode:
            raise Refused("key_missing")
        return await read_razorpay(ReadOnlyRazorpayClient(), account, donation, disputes)
    except (RazorpayError, StripeError):
        raise Refused("provider_unavailable") from None


async def _stored(cur, donation_id: str) -> tuple[dict, list, dict, dict]:
    """The donation, its current evidence, the monitor's latest listing by reference and the accounting switch."""
    await cur.execute(f"""SELECT d.id::text AS id, d.payment_provider::text AS provider, d.payment_account, d.amount,
        d.currency::text AS currency, d.payment_status, d.provider_payment_id, d.provider_order_id,
        d.legacy_source_table, ({V2_PROVENANCE}) AS v2, coalesce(r.applied_reversed_paise, 0) AS applied, r.hold
        FROM public.donations d LEFT JOIN public.donation_reversals r ON r.donation_id = d.id WHERE d.id = %s""",
                      (donation_id,))
    donation = await cur.fetchone()
    if donation is None:
        raise Refused("not_found")
    if not donation["v2"] or donation["payment_status"] != "success" or not donation["provider_payment_id"]:
        raise Refused("not_paid")
    pid = donation["provider_payment_id"]
    # said_*: the provider's own word; the rest: with what two people confirmed, which decides about money (9159)
    await cur.execute("""SELECT c.kind, c.provider_ref, c.provider_payment_id, c.donation_id::text AS donation_id,
        c.match_type, c.phase, c.status, c.amount_paise, c.currency, c.amount_deducted_paise, c.conflicting,
        k.status AS said_status, k.amount_deducted_paise AS said_deducted, k.conflicting AS said_conflicting,
        k.outcome_contradicts, k.outcome_needed AND NOT k.outcome_clear AS unclear
        FROM public.payment_integrity_current c JOIN public.payment_case_current k ON k.provider_ref = c.provider_ref
        WHERE c.donation_id = %s OR c.provider_payment_id = %s""", (donation_id, pid))
    current = await cur.fetchall()
    await cur.execute("SELECT kind, provider_ref, provider_status, phase, amount, currency, deducted "
                      "FROM public.stripe_reconciler_last_seen WHERE provider_payment_id = %s", (pid,))
    seen = {r["provider_ref"]: r for r in await cur.fetchall()}
    await cur.execute("SELECT dispute_mode, stripe_dispute_mode FROM public.payment_accounting_state")
    return donation, current, seen, await cur.fetchone()


def _disputes(current: list, seen: dict) -> list[str]:
    """Razorpay lists no disputes by payment: every one the evidence or the monitor knows, each read by its id."""
    return sorted({r["provider_ref"] for r in (*current, *seen.values()) if r["kind"] == "dispute"})


def review(evidence: dict, donation: dict, current: list, seen: dict, state: dict) -> dict:
    """What a record would do, for the owner's eyes only: the definer decides. Per item `standing`: recorded (current
    evidence says it), to_record (the monitor listed exactly this), waiting (neither, or a state nobody maps)."""
    now, after, items = {r["provider_ref"]: r for r in current}, [], []
    for i in evidence["items"]:
        if evidence["provider"] == "stripe":
            phase, status = ((None, stripe_integrity.REFUND_STATUS.get(i["status"])) if i["kind"] == "refund"
                             else stripe_integrity.DISPUTE_STATUS.get(i["status"], (None, None)))
        else:
            phase, status = i["phase"], i["status"]
        row, listed = now.get(i["provider_ref"]), seen.get(i["provider_ref"])
        # evidence of no donation, or of another payment, is not this payment's (the definer's rule)
        ours = row and (row["provider_payment_id"], row["donation_id"]) == (donation["provider_payment_id"], donation["id"])
        # unclear: "closed", but not by every message: the owner's record says it clearly
        if ours and not (row["said_conflicting"] or row["unclear"]) and (
                row["phase"], row["said_status"], row["amount_paise"], row["currency"], row["said_deducted"]) == (
                phase, status, i["amount"], i["currency"], i["deducted"]):
            standing = "recorded"
        elif status and listed and all(listed[a] == i[b] for a, b in (
                ("provider_status", "status"), ("phase", "phase"), ("amount", "amount"), ("currency", "currency"),
                ("deducted", "deducted"))):
            standing = "to_record"
            after.append({"kind": i["kind"], "provider_ref": i["provider_ref"], "phase": phase, "status": status,
                          "provider_payment_id": donation["provider_payment_id"], "donation_id": donation["id"],
                          "match_type": "payment", "amount_paise": i["amount"], "currency": i["currency"],
                          "amount_deducted_paise": i["deducted"],
                          "conflicting": bool(ours and row["outcome_contradicts"])})
        else:
            standing = "waiting"
        items.append({**i, "standing": standing})
    replaced = {r["provider_ref"] for r in after}
    rows = [r for r in current if r["donation_id"] == donation["id"] and r["provider_ref"] not in replaced] + after
    result = accounting.evaluate_in_mode(
        donation, rows, accounting.gateway_mode(donation, state["dispute_mode"], state["stripe_dispute_mode"]))
    return {"donation_id": donation["id"], "digest": digest(evidence), "evidence": {**evidence, "items": items},
            "ledger": {"reversed_now": donation["applied"], "hold_now": donation["hold"],
                       "reversed_after": donation["applied"] if result.hold else result.reversed_paise,
                       "hold_after": result.hold}}


def _raise(code: str):
    status, message = REFUSALS[code]
    raise AuthError(status, message, code, code=code) from None


def _donation_id(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        _raise("not_found")


class RecordIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    reason: StrictStr = Field(min_length=20, max_length=500)


async def _fetch(request: Request, donation_id: str) -> tuple[dict, datetime, tuple]:
    service = request.app.state.payments
    async with service.repo._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        stored = await _stored(cur, donation_id)
    # no connection is held while the provider answers
    evidence, shown_at = await read(service, request.app.state.settings, stored[0], _disputes(stored[1], stored[2]))
    return evidence, shown_at, stored


@router.get("/{donation_id}")
async def review_lost_reversal(donation_id: str, request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    """What the provider shows now for this payment, and what a record of it would change. Writes nothing."""
    did = _donation_id(donation_id)
    try:
        evidence, _, stored = await _fetch(request, did)
        return review(evidence, *stored)
    except Refused as refused:
        _raise(str(refused))


@router.post("/{donation_id}")
async def record_lost_reversal(donation_id: str, body: RecordIn, request: Request,
                               current: CurrentUser = Depends(require_admin),
                               stepup: StepUp = Depends(step_up(ACTION))) -> dict:
    """Step-up payment.reversal.record on donation:{id} with {evidence, payment, reason, references}: the reviewed
    evidence hash. Owner account only, a passkey in draft enforcement too. Every refusal leaves the grant unspent."""
    did, reason = _donation_id(donation_id), body.reason.strip(" ")
    try:
        evidence, shown_at, _ = await _fetch(request, did)
        if digest(evidence) != body.digest:
            raise Refused("evidence_changed")
        target = f"donation:{did}"
        params = {"evidence": body.digest, "payment": evidence["payment_id"], "reason": reason,
                  "references": len(evidence["items"])}
        grant = stepup.bind(target, params)
        if grant is None:
            raise StepUpRequired(ACTION, target, params)
        repo = request.app.state.payments.repo
        async with repo._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await consume(cur, grant)
            await cur.execute("SELECT o_result, o_recorded FROM public.payment_owner_reversal_record(%s, %s, %s, %s, %s)",
                              (did, Jsonb(evidence), shown_at, body.digest, reason))
            row = await cur.fetchone()
            if row["o_result"] != "recorded":
                raise Refused(row["o_result"])  # rolls back: nothing recorded, the grant is not spent
            outcome = await repo._settle_accounting(cur, did)
    except psycopg.errors.LockNotAvailable:
        _raise("busy")
    except Refused as refused:
        _raise(str(refused))
    security_event("payment_reversal_recorded", level=30, user_id=current.user.id, donation_id=did,
                   count=row["o_recorded"], status=outcome, client_ip=client_ip(request))
    return {"donation_id": did, "result": "recorded", "recorded": row["o_recorded"], "accounting": outcome}
