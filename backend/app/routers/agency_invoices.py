"""Partner Program invoicing (migration 0074): per-agency thresholds, invoice submission with a reservation, and admin
review. Fail-closed: NOTHING HERE MAKES AN INVOICE PAYABLE or moves money. An administrator may record a payment made by
hand (migration 0106), switched off by default.

The database definers decide every rule (balance, threshold, reservation, transitions, step-up); these routes only
authenticate, check the uploaded document's metadata in the PRIVATE invoice store, and map the definers' results.

Placeholders, each standing in for an open decision (see the migration): eligibility stays 0 until the funds-control
reconciler exists (02 §8), so every submission is refused with its maximum eligible amount; a document stays
quarantined, never reviewed or served, until the D2 scanner (0077, app.agency.invoice_scan, off by default) stores a
PASS; approval needs an
agency verification (G7) nothing records yet; a negative balance (D7, OD-L3) refuses submission and is flagged.
The portal shows aggregate balances only, never a creator or a donation (CR-02).
"""

import hashlib
import json
import uuid
from datetime import UTC, date, datetime
from typing import Literal

import psycopg
from fastapi import APIRouter, Depends, Header, Query, Request
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from app.agency.auth import AgencyPrincipal, agency_auth, require_agency
from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.service import AuthError
from app.routers.ledger_settlements import ReceiptDocument
from app.security.audit import security_event
from app.storage.r2 import INVOICE_CONTENT_TYPE, INVOICE_GET_SECONDS, ObjectStore, StorageError
from app.stepup.actions import StepUp, signable, step_up, uid
from app.stepup.grants import consume

portal_invoices_router = APIRouter(prefix="/api/v1/agency/invoices", tags=["agency"])
admin_invoices_router = APIRouter(prefix="/api/v1/admin/agency-invoices", tags=["agency"])
admin_agency_invoicing_router = APIRouter(prefix="/api/v1/admin/agencies", tags=["agency"])

MAX_DOCUMENT_BYTES = 5 * 1024 * 1024
UPLOAD_LIMIT = ("agency:invoice-upload", 30, 24 * 3600)  # per agency per day
SUBMIT_LIMIT = ("agency:invoice-submit", 30, 24 * 3600)
_INVOICE_COLUMNS = ("id::text, currency, amount_minor, invoice_number, invoice_date, state, document_state, "
                    "decision_reason, decided_at, created_at")
# 0106: the live (not voided) payment of a paid invoice, or null: what was paid by hand, never an account detail
_PAYMENT = ("(SELECT jsonb_build_object('paid_on', p.paid_on, 'method', p.method, 'reference', p.reference) "
            "FROM public.agency_invoice_payments p WHERE p.invoice_id = i.id AND NOT EXISTS "
            "(SELECT 1 FROM public.agency_invoice_payment_voids v WHERE v.payment_id = p.id)) AS payment")
# 0106, admin list only: the newest voided payment no later record corrected, or null: the id a correction must name
_VOIDED_PAYMENT = (
    "(SELECT jsonb_build_object('id', p.id, 'reference', p.reference, 'method', p.method, 'paid_on', p.paid_on) "
    "FROM public.agency_invoice_payments p JOIN public.agency_invoice_payment_voids v ON v.payment_id = p.id "
    "WHERE p.invoice_id = i.id AND NOT EXISTS (SELECT 1 FROM public.agency_invoice_payments r "
    "WHERE r.corrects_payment_id = p.id) ORDER BY p.recorded_at DESC, p.id DESC LIMIT 1) AS voided_payment")

# The newest D2 scan attempt of an invoice's document (0077) for the admin list, or null: outcome pending | pass | reject
# | retry, its reason code, whether the PDF links out (/URI: flagged for the reviewer, never a reject) and the attempts.
_LATEST_SCAN = ("(SELECT jsonb_build_object('outcome', s.outcome, 'reason', s.reason, 'finished_at', s.finished_at, "
                "'uri', COALESCE(s.evidence -> 'uri' = 'true'::jsonb, false), 'attempts', "
                "(SELECT count(*) FROM public.agency_invoice_document_scans c WHERE c.invoice_id = i.id)) "
                "FROM public.agency_invoice_document_scans s WHERE s.invoice_id = i.id ORDER BY s.id DESC LIMIT 1)")

_SUBMIT_REFUSALS = {
    "not_authorized": (403, "This agency account cannot submit invoices"),
    "agency_inactive": (409, "A suspended or closed agency cannot submit invoices"),
    "bad_request": (400, "Check the invoice: names and address not blank, the date at most one day ahead"),
    "no_threshold": (409, "No invoice threshold is configured for this currency yet"),
    "negative_balance": (409, "The balance is below zero after a reversal; HyperChat will review it"),
    "below_threshold": (422, "The eligible balance has not reached this agency's invoice threshold"),
    "over_limit": (422, "The amount is greater than the eligible, unreserved balance"),
    "duplicate_number": (409, "An invoice with this number already exists"),
    "duplicate_document": (409, "This document was already submitted"),
    "idempotency_conflict": (409, "This Idempotency-Key was used for a different invoice"),
    # 0080: a for-cause hold, told to the agency neutrally (it never learns of a fraud hold from an error)
    "invoicing_on_hold": (409, "Invoicing is on hold for this agency"),
    "unknown_currency": (422, "This currency is not supported for agency invoices"),
}
_SUBMIT_CODES = {"for_cause_hold": "invoicing_on_hold"}
_DECIDE_REFUSALS = {
    "not_authorized": (403, "Only an active administrator can decide on invoices"),
    "bad_request": (400, "action must be review, approve, reject or invalidate (reason at most 500 characters)"),
    "reason_required": (400, "A reason is required to reject or invalidate"),
    "not_found": (404, "Invoice not found"),
    "invalid_transition": (409, "This invoice cannot take that decision in its current state"),
    "document_unverified": (409, "The document has not passed validation (the PDF scan must pass first: owner decision D2)"),
    # 0138 (SR-A2-1): a void does not say that the money came back
    "payment_recorded": (409, "This invoice had a payment, so it cannot be invalidated, even after a void"),
    "clearance_open": (409, "The owner has cleared a transfer for this invoice: money may be on its way"),
    "transfer_reported": (409, "A transfer was reported for this invoice"),
    "reference_conflict": (409, "A bank reference of this invoice was also reported for another one: the owner decides first"),
    "agency_unverified": (409, "The agency's identity and payment details are not verified yet (G7)"),
    "agency_suspended": (409, "The agency is suspended: approval is held pending review"),
    # 0080 (admin only)
    "for_cause_hold": (409, "A for-cause hold is open on this agency: approval waits for the owner's decision"),
    "balance_insufficient": (409, "The agency's balance no longer covers this invoice (a hold, a withheld decision or "
                                  "a refund after submission): approval is refused"),
}
_THRESHOLD_REFUSALS = {
    "not_authorized": (403, "Only an active administrator can set an invoice threshold"),
    "reason_required": (400, "reason is required (at most 500 characters)"),
    "bad_request": (400, "currency must be a 3-letter code and minimum_minor positive"),
    "not_found": (404, "Agency not found"),
    "agency_closed": (409, "A closed agency takes no new threshold"),
    "unknown_currency": (422, "This currency is not supported for agency invoices"),
}


class _Refused(Exception):
    pass


class SubmitRefused(AuthError):
    """A refused submission: a machine-readable code, and the maximum eligible amount when the size was the cause."""

    def __init__(self, result: str, maximum: int | None) -> None:
        result = _SUBMIT_CODES.get(result, result)
        status, message = _SUBMIT_REFUSALS[result]
        super().__init__(status, message, result, code=result)
        self.maximum = maximum

    def body(self) -> dict:
        body = super().body()
        return body if self.maximum is None else {**body, "maximum_eligible_minor": self.maximum}


def _uuid(value: str, missing: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise AuthError(404, missing, "not_found") from None


def _iso(row: dict) -> dict:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in row.items()}


def _store(request: Request) -> ObjectStore:
    store = getattr(request.app.state, "invoice_store", None)
    if store is None:  # never the public media store
        raise AuthError(503, "Invoice documents are not available right now", "invoice_store_unavailable")
    return store


def quarantine_key(agency_id: str, document_id: str) -> str:
    return f"agency-invoices-quarantine/{agency_id}/{document_id}.pdf"


def clean_key(agency_id: str, document_id: str) -> str:
    return f"agency-invoices/{agency_id}/{document_id}.pdf"


async def _known_currency(cur, currency: str) -> bool:
    """0103: agency money uses only the currencies with a recorded precision (a trigger refuses any other)."""
    await cur.execute("SELECT 1 FROM public.agency_currency_precision WHERE currency = %s", (currency,))
    return await cur.fetchone() is not None


async def _balance(cur, agency_id: str) -> list[dict]:
    await cur.execute("SELECT currency, eligible_minor, reserved_minor, available_minor, threshold_minor, paid_minor "
                      "FROM public.agency_invoice_balance(%s)", (agency_id,))
    return await cur.fetchall()


async def _document_link(request: Request, agency_id: str, invoice_id: str) -> dict:
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT document_id::text, document_state, invoice_number FROM public.agency_invoices "
                          "WHERE id = %s AND agency_id = %s", (invoice_id, agency_id))
        row = await cur.fetchone()
    if row is None:
        raise AuthError(404, "Invoice not found", "not_found")
    if row["document_state"] != "clean":  # quarantined documents are never served (D2)
        raise AuthError(409, "The document has not passed validation yet", "document_unverified")
    try:
        url = _store(request).presign_invoice_get(clean_key(agency_id, row["document_id"]),
                                                  filename=f"invoice-{row['invoice_number']}.pdf")
    except StorageError:
        raise AuthError(502, "Invoice documents are not available right now", "storage_error") from None
    return {"url": url, "expires_in": INVOICE_GET_SECONDS}


# ── agency portal ────────────────────────────────────────────────────────────────────────────────────────────────

class DocumentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    size: StrictInt = Field(ge=1, le=MAX_DOCUMENT_BYTES)


class InvoiceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: StrictStr = Field(max_length=36)
    document_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    currency: StrictStr = Field(pattern=r"^[A-Z]{3}$")
    amount_minor: StrictInt = Field(ge=1, le=10**15)
    invoice_number: StrictStr = Field(min_length=1, max_length=64)
    invoice_date: date
    legal_name: StrictStr = Field(min_length=1, max_length=200)
    tax_id: StrictStr | None = Field(default=None, max_length=64)
    billing_address: StrictStr = Field(min_length=1, max_length=500)


@portal_invoices_router.get("")
async def agency_invoices(request: Request, principal: AgencyPrincipal = Depends(require_agency)) -> dict:
    """The agency's aggregate balance per currency and its own invoices. Never a creator or a donation."""
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        balance = await _balance(cur, principal.agency_id)
        await cur.execute(f"SELECT {_INVOICE_COLUMNS}, {_PAYMENT} FROM public.agency_invoices i WHERE agency_id = %s "
                          "ORDER BY created_at DESC LIMIT 200", (principal.agency_id,))
        invoices = [_iso(r) for r in await cur.fetchall()]
    return {"balance": balance, "invoices": invoices}


@portal_invoices_router.post("/documents", status_code=201)
async def invoice_document_upload(body: DocumentIn, request: Request,
                                  principal: AgencyPrincipal = Depends(require_agency)) -> dict:
    """A presigned PUT into the private store's quarantine prefix, for one PDF of exactly `size` bytes."""
    store = _store(request)
    if principal.agency_status != "active" and principal.access != "restricted":  # OD-P5 restricted portal (0080)
        raise AuthError(409, "A suspended or closed agency cannot submit invoices", "agency_inactive")
    if not await agency_auth(request).limiter.hit_rate_limit(f"agency:{principal.agency_id}", *UPLOAD_LIMIT):
        raise AuthError(429, "Too many uploads today. Please try again tomorrow.", "rate_limited")
    document_id = str(uuid.uuid4())
    try:
        url = store.presign_invoice_put(quarantine_key(principal.agency_id, document_id), content_length=body.size)
    except StorageError:
        raise AuthError(502, "Invoice documents are not available right now", "storage_error") from None
    return {"document_id": document_id, "upload_url": url, "content_type": INVOICE_CONTENT_TYPE, "size": body.size}


@portal_invoices_router.post("", status_code=201)
async def submit_invoice(body: InvoiceIn, request: Request, principal: AgencyPrincipal = Depends(require_agency),
                         idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=128)) -> dict:
    """Submit an uploaded PDF as an invoice: the amount is reserved atomically (one per-agency lock in the definer)
    or refused with the maximum eligible amount. A replay with the same Idempotency-Key and body answers the first
    result; another body is refused."""
    store = _store(request)
    document_id = _uuid(body.document_id, "Document not found")
    if not await agency_auth(request).limiter.hit_rate_limit(f"agency:{principal.agency_id}", *SUBMIT_LIMIT):
        raise AuthError(429, "Too many invoices today. Please try again tomorrow.", "rate_limited")
    try:
        head = await store.head_invoice_upload(quarantine_key(principal.agency_id, document_id))
    except StorageError:
        raise AuthError(502, "Invoice documents are not available right now", "storage_error") from None
    if head is None or head.content_type != INVOICE_CONTENT_TYPE or not 1 <= head.size <= MAX_DOCUMENT_BYTES:
        raise AuthError(400, "Upload the PDF first (one PDF, at most 5 MB)", "document_missing")
    try:  # the duplicate-document guard keys on the server's own hash of the bytes, never only the client's
        data = await store.read_invoice_upload(quarantine_key(principal.agency_id, document_id),
                                               max_bytes=MAX_DOCUMENT_BYTES)
    except StorageError:
        raise AuthError(400, "Upload the PDF first (one PDF, at most 5 MB)", "document_missing") from None
    if not data.startswith(b"%PDF-"):
        raise AuthError(400, "The document is not a PDF", "document_not_pdf")
    if hashlib.sha256(data).hexdigest() != body.document_sha256:
        raise AuthError(400, "The uploaded document does not match document_sha256", "document_mismatch")
    request_hash = hashlib.sha256(json.dumps(body.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()
    async with request.app.state.db.connection() as conn, conn.transaction(), \
            conn.cursor(row_factory=dict_row) as cur:
        if not await _known_currency(cur, body.currency):
            raise SubmitRefused("unknown_currency", None)
        await cur.execute("SELECT o_result, o_invoice_id::text, o_maximum FROM public.agency_invoice_submit("
                          "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                          (principal.agency_id, principal.account_id, document_id, body.currency, body.amount_minor,
                           body.invoice_number, body.invoice_date, body.legal_name, body.tax_id,
                           body.billing_address, body.document_sha256, len(data), idempotency_key, request_hash))
        row = await cur.fetchone()
    result = row["o_result"]
    if result not in ("submitted", "replayed"):
        raise SubmitRefused(result, row["o_maximum"])
    if result == "submitted":
        security_event("agency_invoice_submitted", level=20, agency_id=principal.agency_id,
                       invoice_id=row["o_invoice_id"], client_ip=client_ip(request))
    return {"id": row["o_invoice_id"], "result": result}


@portal_invoices_router.get("/{invoice_id}/document")
async def agency_invoice_document(invoice_id: str, request: Request,
                                  principal: AgencyPrincipal = Depends(require_agency)) -> dict:
    return await _document_link(request, principal.agency_id, _uuid(invoice_id, "Invoice not found"))


# ── admin ────────────────────────────────────────────────────────────────────────────────────────────────────────

class ThresholdIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    currency: StrictStr = Field(pattern=r"^[A-Z]{3}$")
    minimum_minor: StrictInt = Field(ge=1, le=10**15)
    reason: StrictStr = Field(min_length=1, max_length=500)


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["review", "approve", "reject", "invalidate"]
    reason: StrictStr | None = Field(default=None, max_length=500)


@admin_agency_invoicing_router.get("/{agency_id}/invoice-balance")
async def admin_invoice_balance(agency_id: str, request: Request,
                                current: CurrentUser = Depends(require_admin)) -> dict:
    agency_id = _uuid(agency_id, "Agency not found")
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT 1 FROM public.agencies WHERE id = %s", (agency_id,))
        if await cur.fetchone() is None:
            raise AuthError(404, "Agency not found", "not_found")
        balance = await _balance(cur, agency_id)
        await cur.execute("SELECT id::text, currency, minimum_minor, previous_minor, set_by::text, reason, created_at "
                          "FROM public.agency_invoice_thresholds WHERE agency_id = %s ORDER BY created_at DESC",
                          (agency_id,))
        thresholds = [_iso(r) for r in await cur.fetchall()]
    return {"balance": balance, "thresholds": thresholds}


@admin_agency_invoicing_router.post("/{agency_id}/invoice-thresholds", status_code=201)
async def set_invoice_threshold(agency_id: str, body: ThresholdIn, request: Request,
                                current: CurrentUser = Depends(require_admin),
                                stepup: StepUp = Depends(step_up("agency.invoice_threshold.set"))) -> dict:
    """The agency's minimum invoice amount in one currency (newest in force; history immutable). Step-up
    agency.invoice_threshold.set on agency:{id} with {currency, minimum_minor}."""
    agency_id = _uuid(agency_id, "Agency not found")
    grant = stepup.bind(f"agency:{uid(agency_id)}", {"currency": body.currency, "minimum_minor": body.minimum_minor})
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), \
                conn.cursor(row_factory=dict_row) as cur:
            if not await _known_currency(cur, body.currency):
                raise _Refused("unknown_currency")
            await consume(cur, grant)
            await cur.execute("SELECT o_result, o_threshold_id::text FROM public.agency_invoice_threshold_set("
                              "%s, %s, %s, %s, %s)",
                              (agency_id, current.user.id, body.currency, body.minimum_minor, body.reason))
            row = await cur.fetchone()
            if row["o_result"] != "set":
                raise _Refused(row["o_result"])
    except _Refused as refused:
        status, message = _THRESHOLD_REFUSALS[str(refused)]
        raise AuthError(status, message, str(refused)) from None
    security_event("agency_invoice_threshold_set", level=20, user_id=current.user.id, agency_id=agency_id,
                   threshold_id=row["o_threshold_id"], client_ip=client_ip(request))
    return await admin_invoice_balance(agency_id, request, current)


@admin_invoices_router.get("")
async def admin_list_invoices(request: Request, current: CurrentUser = Depends(require_admin),
                              state: Literal["submitted", "under_review", "approved", "paid", "rejected",
                                             "invalidated", "all"] = Query("submitted"),
                              limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=100_000)) -> dict:
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT count(*) AS n FROM public.agency_invoices WHERE %s = 'all' OR state = %s",
                          (state, state))
        total = (await cur.fetchone())["n"]
        await cur.execute(f"SELECT {_INVOICE_COLUMNS}, {_PAYMENT}, {_VOIDED_PAYMENT}, agency_id::text, legal_name, "
                          f"tax_id, billing_address, {_LATEST_SCAN} AS scan, t.s -> 'clearance' AS clearance, "
                          "t.s -> 'exception' AS exception FROM public.agency_invoices i CROSS JOIN LATERAL "
                          "(SELECT public.agency_invoice_transfer_summary(i.id) AS s) t WHERE %s = 'all' OR state = %s "
                          "ORDER BY created_at DESC, i.id LIMIT %s OFFSET %s", (state, state, limit, offset))
        return {"total": total, "limit": limit, "offset": offset, "invoices": [_iso(r) for r in await cur.fetchall()]}


@admin_invoices_router.get("/negative-balances")
async def admin_negative_balances(request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    """D7 (OD-L3 open): agencies whose balance a reversal took below zero; submission is refused until reviewed."""
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT g.id::text AS agency_id, b.currency, b.eligible_minor, b.reserved_minor, "
                          "b.available_minor FROM public.agencies g "
                          "CROSS JOIN LATERAL public.agency_invoice_balance(g.id) b WHERE b.available_minor < 0 "
                          "ORDER BY g.id, b.currency")
        return {"agencies": await cur.fetchall()}


@admin_invoices_router.post("/{invoice_id}/decision")
async def decide_invoice(invoice_id: str, body: DecisionIn, request: Request,
                         current: CurrentUser = Depends(require_admin),
                         stepup: StepUp = Depends(step_up("agency.invoice.decide"))) -> dict:
    """review | approve | reject | invalidate. Step-up agency.invoice.decide on agency-invoice:{id} with {action}.
    Rejection and invalidation release the reservation exactly once; approval is a reviewed claim, never a payment."""
    invoice_id = _uuid(invoice_id, "Invoice not found")
    grant = stepup.bind(f"agency-invoice:{uid(invoice_id)}", {"action": body.action})
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), \
                conn.cursor(row_factory=dict_row) as cur:
            await consume(cur, grant)
            await cur.execute("SELECT o_result, o_state FROM public.agency_invoice_decide(%s, %s, %s, %s)",
                              (invoice_id, current.user.id, body.action, body.reason))
            row = await cur.fetchone()
            if row["o_result"] != "decided":
                raise _Refused(row["o_result"])
    except _Refused as refused:
        status, message = _DECIDE_REFUSALS[str(refused)]
        raise AuthError(status, message, str(refused)) from None
    security_event("agency_invoice_decided", level=20, user_id=current.user.id, invoice_id=invoice_id,
                   action=body.action, client_ip=client_ip(request))
    return {"id": invoice_id, "state": row["o_state"]}


@admin_invoices_router.get("/{invoice_id}/document")
async def admin_invoice_document(invoice_id: str, request: Request,
                                 current: CurrentUser = Depends(require_admin)) -> dict:
    invoice_id = _uuid(invoice_id, "Invoice not found")
    async with request.app.state.db.connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT agency_id::text FROM public.agency_invoices WHERE id = %s", (invoice_id,))
        row = await cur.fetchone()
    if row is None:
        raise AuthError(404, "Invoice not found", "not_found")
    return await _document_link(request, row[0], invoice_id)


# ── admin: agency payment records (Partner item 12, migration 0106; OD-P7: one full payment per invoice) ───────────

class Evidence(BaseModel):
    """What the bank's evidence for a transfer shows: the time to the minute, or null if it shows only the day, and the
    documents by their hash. The files stay with the owner."""
    model_config = ConfigDict(extra="forbid")
    transferred_at: StrictInt | None = Field(ge=1, le=99_999_999_999, multiple_of=60)  # seconds since 1970; no default
    documents: list[ReceiptDocument] = Field(min_length=1, max_length=20)


def signed_documents(documents: list[ReceiptDocument]) -> list[dict]:
    """In the order the database signs them; a file's name is not signed."""
    return sorted(({"kind": d.kind, "sha256": d.sha256} for d in documents), key=lambda d: (d["kind"], d["sha256"]))


class PaymentIn(Evidence):
    """What an administrator paid by hand: the record moves no money and calls no provider."""
    paid_on: date
    method: Literal["bank_transfer", "wire", "other"]
    reference: StrictStr = Field(min_length=1, max_length=64, pattern=r"^\S(.*\S)?$")  # the definer btrims: none to trim
    note: StrictStr | None = Field(default=None, max_length=500)
    payout_line_ref: StrictStr | None = Field(default=None, max_length=100)  # optional free text, read by nothing


class VoidIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: StrictStr = Field(min_length=1, max_length=500)


class CorrectionIn(PaymentIn):
    """A NEW payment record replacing a voided one of the same invoice, with the same reference. Nothing is sent to
    a bank; the voided record and its void stay as they are."""
    corrects_payment_id: uuid.UUID
    correction_reason: StrictStr = Field(min_length=1, max_length=500)


def payment_params(body: PaymentIn) -> dict:
    """What the passkey approves for a payment, or for the correction of a voided one."""
    params = {"method": body.method, "reference": signable(body.reference, "reference"), "paid_on": body.paid_on.isoformat(),
              "transferred_at": body.transferred_at, "documents": signed_documents(body.documents)}
    return {**params, "corrects": str(body.corrects_payment_id)} if isinstance(body, CorrectionIn) else params


def _evidence(body: PaymentIn) -> tuple:
    at = None if body.transferred_at is None else datetime.fromtimestamp(body.transferred_at, UTC)
    return at, Jsonb([d.model_dump() for d in body.documents])


_PAYMENT_REFUSALS = {
    "not_authorized": (403, "Only an active administrator can record a payment"),
    "bad_request": (400, "Check the payment date (the Indian day of the transfer, not in the future, not before the invoice "
                         "date), its time (a whole minute), method, reference and documents"),
    "not_found": (404, "Invoice not found"),
    "payments_disabled": (409, "Agency payments are not switched on"),
    "invalid_state": (409, "Only an approved invoice can be paid, and only a paid one voided"),
    "agency_suspended": (409, "The agency is suspended: payments are held"),
    "for_cause_hold": (409, "The agency's payments are held pending the owner's decision"),
    "agency_closed": (409, "The agency is closed for cause"),
    "agency_unverified": (409, "The agency's identity and payment details are not verified"),
    "country_not_enabled": (409, "Agency payouts are not enabled in this agency's country"),
    "currency_not_enabled": (409, "Agency payouts are not enabled in this currency for the agency's country"),
    "negative_balance": (409, "The agency's balance is negative: review it before paying"),
    "reference_voided": (409, "This reference belongs to a voided payment of this invoice: use a correction"),
    "reference_in_use": (409, "This reference is already recorded for a live payment"),
    "reference_other_invoice": (409, "This reference was recorded for another invoice and cannot be used for this one"),
    "reason_required": (400, "A reason is required to void or correct a payment"),
    "correction_target_invalid": (404, "The payment to correct was not found on this invoice"),
    "correction_target_live": (409, "Only a voided payment can be corrected"),
    "already_corrected": (409, "This voided payment already has a correction"),
    "correction_not_latest": (409, "Correct the newest voided payment of this invoice"),
    "correction_required": (409, "This invoice has a voided payment: record the next payment as a correction of it, "
                                 "with a reason (a returned transfer and a second real one included)"),
    "safeguards_missing": (409, "Agency payments are closed: a required safeguard is not installed yet"),
    # the owner's clearance and reported transfers (app.routers.agency_transfers)
    "report_differs": (409, "This transfer was reported with another day, time or evidence: correct the report first"),
    "transfer_reported": (409, "Another transfer was reported for this invoice: record that one, or the owner decides first"),
    "reference_conflict": (409, "This bank reference was also reported for another invoice: the owner decides first"),
    "already_paid": (409, "This was reported as a second transfer for the invoice: the owner decides first"),
    "invoice_not_approved": (409, "This was reported while the invoice was not approved: the owner decides first"),
}
_SAFEGUARDS_MISSING = "HC123"  # 0123: the database refuses the row while an agency payment safeguard is missing


def _payments_enabled(request: Request) -> None:
    if not request.app.state.settings.agency_payments_enabled:
        raise AuthError(503, "Agency payment records are switched off", "payments_unavailable", "payments_unavailable")


async def _payment_call(request: Request, grant, sql: str, args: tuple, ok: str) -> str:
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await consume(cur, grant)
            await cur.execute(sql, args)
            result, payment_id = await cur.fetchone()
            if result != ok:
                raise _Refused(result)
    except psycopg.Error as exc:  # nothing written, the grant not spent
        if exc.sqlstate != _SAFEGUARDS_MISSING:
            raise
        raise AuthError(*_PAYMENT_REFUSALS["safeguards_missing"], "safeguards_missing", "safeguards_missing") from None
    except _Refused as refused:
        status, message = _PAYMENT_REFUSALS[str(refused)]
        raise AuthError(status, message, str(refused), str(refused)) from None
    return payment_id


@admin_invoices_router.post("/{invoice_id}/payment", status_code=201)
async def record_invoice_payment(invoice_id: str, body: PaymentIn, request: Request,
                                 current: CurrentUser = Depends(require_admin),
                                 stepup: StepUp = Depends(step_up("agency.invoice.pay"))) -> dict:
    """approved -> paid, for the invoice's full amount (step-up agency.invoice.pay on agency-invoice:{id} with
    {method, reference, paid_on, transferred_at, documents}). A transfer without a full proof of the owner's clearance is
    recorded too, with an exception that only the owner decides. 503 while HYPERCHAT_AGENCY_PAYMENTS_ENABLED is false; the database refuses on its own while
    its 'payments' switch record is off."""
    _payments_enabled(request)
    invoice_id = _uuid(invoice_id, "Invoice not found")
    grant = stepup.bind(f"agency-invoice:{uid(invoice_id)}", payment_params(body))
    payment_id = await _payment_call(
        request, grant, "SELECT o_result, o_payment_id::text FROM public.agency_invoice_payment_record("
        "%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (invoice_id, current.user.id, body.paid_on, body.method, body.reference, body.note, body.payout_line_ref,
         *_evidence(body)), "paid")
    security_event("agency_invoice_paid", level=20, user_id=current.user.id, invoice_id=invoice_id,
                   client_ip=client_ip(request))
    return {"id": invoice_id, "state": "paid", "payment_id": payment_id}


@admin_invoices_router.post("/{invoice_id}/payment/correct", status_code=201)
async def correct_invoice_payment(invoice_id: str, body: CorrectionIn, request: Request,
                                  current: CurrentUser = Depends(require_admin),
                                  stepup: StepUp = Depends(step_up("agency.invoice.payment.correct"))) -> dict:
    """approved -> paid again, by a NEW record that replaces a voided payment of this invoice and reuses its reference
    (step-up agency.invoice.payment.correct on agency-invoice:{id} with a payment's values and {corrects}: the passkey
    approval is bound to the corrected record, so a plain payment grant cannot be used). A reason is required. The
    voided record and its void are never changed; no bank transfer is initiated."""
    _payments_enabled(request)
    invoice_id = _uuid(invoice_id, "Invoice not found")
    corrects = str(body.corrects_payment_id)
    grant = stepup.bind(f"agency-invoice:{uid(invoice_id)}", payment_params(body))
    payment_id = await _payment_call(
        request, grant, "SELECT o_result, o_payment_id::text FROM public.agency_invoice_payment_correct("
        "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (invoice_id, current.user.id, corrects, body.paid_on, body.method, body.reference, body.correction_reason,
         body.note, body.payout_line_ref, *_evidence(body)), "paid")
    security_event("agency_invoice_payment_corrected", level=20, user_id=current.user.id, invoice_id=invoice_id,
                   client_ip=client_ip(request))
    return {"id": invoice_id, "state": "paid", "payment_id": payment_id, "corrects_payment_id": corrects}


@admin_invoices_router.post("/{invoice_id}/payment/void")
async def void_invoice_payment(invoice_id: str, body: VoidIn, request: Request,
                               current: CurrentUser = Depends(require_admin),
                               stepup: StepUp = Depends(step_up("agency.invoice.payment.void"))) -> dict:
    """paid -> approved (step-up agency.invoice.payment.void on agency-invoice:{id} with {action: void}). The payment
    record stays, voided by a sibling event; its reference is reused only by a correction of this invoice."""
    _payments_enabled(request)
    invoice_id = _uuid(invoice_id, "Invoice not found")
    grant = stepup.bind(f"agency-invoice:{uid(invoice_id)}", {"action": "void"})
    payment_id = await _payment_call(
        request, grant, "SELECT o_result, o_payment_id::text FROM public.agency_invoice_payment_void(%s, %s, %s)",
        (invoice_id, current.user.id, body.reason), "voided")
    security_event("agency_invoice_payment_voided", level=20, user_id=current.user.id, invoice_id=invoice_id,
                   client_ip=client_ip(request))
    return {"id": invoice_id, "state": "approved", "payment_id": payment_id}
