"""The owner's clearance before an agency transfer, and the record of a transfer that happened (SR-A2-2, migration
"agency transfer clearance"). NOTHING HERE MOVES MONEY; agency payments stay closed.

  GET  /api/v1/admin/agency-invoices/{id}/clearance             the last look before the click at the bank: `result` is
       "ok" or why not, and `sign` holds the values a clearance is given for
  POST /api/v1/admin/agency-invoices/{id}/clearance             only the recorded owner: 24 hours, for these values
  POST /api/v1/admin/agency-invoices/{id}/clearance/release     only the recorded owner; refused until the owner has set
       how far the bank statement must reach past the end (`waiting_time_not_set`)
  POST /api/v1/admin/agency-invoices/{id}/transfer-report       any administrator, also while agency payments are closed:
       closed means that no money may leave, never that a transfer stays unwritten
  GET  /api/v1/admin/agency-transfer-exceptions                 every transfer without a full proof, undecided ones first
  POST /api/v1/admin/agency-transfer-exceptions/{id}/resolution only the recorded owner

Each POST needs its passkey while step-up is a draft too. The database takes the actor from the passkey, builds the signed
values from what it stores, and decides every rule; a refusal rolls back, so the approval stays unspent.
"Authorized" rests on the day and time the administrator read in the bank's evidence. Only its hash is kept here: the
owner keeps the files.
"""

from datetime import date
from typing import Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, Request
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.service import AuthError
from app.routers.agency_invoices import (
    _PAYMENT_REFUSALS,
    Evidence,
    _payments_enabled,
    _Refused,
    _uuid,
    signed_documents,
)
from app.routers.ledger_settlements import ReceiptDocument
from app.security.audit import security_event
from app.stepup.actions import StepUp, signable, step_up
from app.stepup.grants import Grant, StepUpRefused, consume

admin_transfers_router = APIRouter(prefix="/api/v1/admin", tags=["agency"])

_REFUSALS = {
    **_PAYMENT_REFUSALS,
    "not_authorized": (403, "Only an active, signed-in administrator can do this"),
    "not_owner": (403, "Only the recorded owner account can do this"),
    "owner_unset": (409, "The owner has not recorded the approver account yet"),
    "owner_inactive": (409, "The recorded owner account is not an active administrator"),
    "step_up_required": (403, "Approve this action with your passkey"),
    "bad_request": (400, "Check the day, the time (a whole minute, not in the future), the reference, the reason and the "
                         "documents"),
    "invalid_state": (409, "Only an approved invoice can be cleared"),
    "already_cleared": (409, "This invoice has a clearance that is still valid"),
    "clearance_changed": (409, "The clearance ended because the bank details or the recorded owner changed; it blocks a "
                               "new one until it is released"),
    "clearance_expired": (409, "The clearance ended after 24 hours; it blocks a new one until it is released"),
    "waiting_time_not_set": (409, "A clearance cannot be released yet: the owner has not set the waiting time"),
    "payment_recorded": (409, "This transfer is already recorded as a payment"),
    "already_reported": (409, "This transfer was already reported for this invoice"),
    "already_resolved": (409, "The owner has already decided on this report"),
    "already_corrected": (409, "This report was already corrected; use the newest one"),
    "amount_differs": (409, "The amount or currency is not the invoice's. This cannot be recorded yet: keep the bank "
                            "evidence and tell the owner"),
}


class ReportIn(Evidence):
    """A transfer as the bank's evidence shows it. `corrects`: the report it replaces, which stays as it is."""
    currency: StrictStr = Field(pattern=r"^[A-Z]{3}$")
    amount_minor: StrictInt = Field(ge=1, le=10**15)
    paid_on: date
    reference: StrictStr = Field(min_length=1, max_length=64, pattern=r"^\S(.*\S)?$")
    reason: StrictStr = Field(min_length=1, max_length=500, pattern=r"\S")
    corrects: UUID | None = None


class ResolutionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: Literal["confirmed", "not_this_invoice"]
    reason: StrictStr = Field(min_length=1, max_length=500, pattern=r"\S")
    documents: list[ReceiptDocument] = Field(min_length=1, max_length=20)


async def _read(request: Request, sql: str, args: tuple) -> dict | None:
    async with request.app.state.db.connection() as conn, conn.cursor() as cur:
        await cur.execute(sql, args)
        row = await cur.fetchone()
    return row[0] if row else None


async def _call(request: Request, grant: Grant | None, sql: str, args: tuple, ok: str) -> dict:
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await consume(cur, grant)
            await cur.execute(sql, args)
            result = (await cur.fetchone())[0]
            if result["result"] != ok:
                raise _Refused(result["result"])  # rolled back: the approval stays unspent
    except _Refused as refused:
        status, message = _REFUSALS[str(refused)]
        raise AuthError(status, message, str(refused), str(refused)) from None
    except psycopg.errors.InsufficientPrivilege as exc:
        if "step-up" not in str(exc):
            raise
        raise StepUpRefused("mismatch") from None  # what would be stored was not approved (e.g. new bank details)
    return result


async def _last_look(request: Request, invoice_id: str) -> dict:
    found = await _read(request, "SELECT public.agency_invoice_clearance_check(%s)", (invoice_id,))
    if found["result"] == "not_found":
        raise AuthError(404, "Invoice not found", "not_found")
    return found


@admin_transfers_router.get("/agency-invoices/{invoice_id}/clearance")
async def check_clearance(invoice_id: str, request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    return await _last_look(request, _uuid(invoice_id, "Invoice not found"))


@admin_transfers_router.post("/agency-invoices/{invoice_id}/clearance", status_code=201)
async def clear_transfer(invoice_id: str, request: Request, current: CurrentUser = Depends(require_admin),
                         stepup: StepUp = Depends(step_up("agency.invoice.clear"))) -> dict:
    """The owner lets one transfer leave (step-up on agency-invoice:{id} with {invoice_number, agency, amount_minor,
    currency, payee_verification}, the `sign` of the GET). 503 while HYPERCHAT_AGENCY_PAYMENTS_ENABLED is false."""
    _payments_enabled(request)
    invoice_id = _uuid(invoice_id, "Invoice not found")
    grant = stepup.require(f"agency-invoice:{invoice_id}", (await _last_look(request, invoice_id))["sign"])
    cleared = await _call(request, grant, "SELECT public.agency_invoice_clear(%s)", (invoice_id,), "cleared")
    security_event("agency_transfer_cleared", level=20, user_id=current.user.id, invoice_id=invoice_id,
                   client_ip=client_ip(request))
    return {"id": invoice_id, **cleared}


@admin_transfers_router.post("/agency-invoices/{invoice_id}/clearance/release")
async def release_clearance(invoice_id: str, request: Request, current: CurrentUser = Depends(require_admin),
                            stepup: StepUp = Depends(step_up("agency.invoice.clearance.release"))) -> dict:
    """Not open yet: the database refuses every release (`waiting_time_not_set`), so nobody is asked for a passkey. The
    migration that sets the waiting time adds what is signed: statement date, reason and documents."""
    return await _call(request, None, "SELECT public.agency_invoice_clearance_release(%s, '{}'::jsonb)",
                       (_uuid(invoice_id, "Invoice not found"),), "released")


@admin_transfers_router.post("/agency-invoices/{invoice_id}/transfer-report", status_code=201)
async def report_transfer(invoice_id: str, body: ReportIn, request: Request,
                          current: CurrentUser = Depends(require_admin),
                          stepup: StepUp = Depends(step_up("agency.transfer.report"))) -> dict:
    """A transfer that happened, with or without a clearance (step-up on agency-invoice:{id} with {agency, amount_minor,
    currency, reference, paid_on, transferred_at, reason, documents, corrects}). It changes no paid amount, and never
    depends on a switch."""
    invoice_id = _uuid(invoice_id, "Invoice not found")
    sign = (await _last_look(request, invoice_id))["sign"]
    record = {"currency": body.currency, "amount_minor": body.amount_minor, "paid_on": body.paid_on.isoformat(),
              "reference": signable(body.reference, "reference"), "transferred_at": body.transferred_at,
              "reason": signable(body.reason.strip(), "reason"), "corrects": str(body.corrects) if body.corrects else None,
              "documents": [d.model_dump() for d in body.documents]}
    grant = stepup.require(f"agency-invoice:{invoice_id}",
                           {**record, "agency": sign["agency"], "documents": signed_documents(body.documents)})
    reported = await _call(request, grant, "SELECT public.agency_transfer_report(%s, %s)", (invoice_id, Jsonb(record)),
                           "reported")
    security_event("agency_transfer_reported", level=20, user_id=current.user.id, invoice_id=invoice_id,
                   exception_id=reported["exception"], client_ip=client_ip(request))
    return {"id": invoice_id, **reported}


_LIST = "SELECT public.agency_transfer_exceptions_list(%s)"
_SHOWN = 1000


async def _exceptions(request: Request, current: CurrentUser) -> list[dict]:
    found = await _read(request, _LIST, (current.user.id,))
    if found["result"] != "ok":
        raise AuthError(*_REFUSALS[found["result"]], found["result"])
    return found["exceptions"]


@admin_transfers_router.get("/agency-transfer-exceptions")
async def list_transfer_exceptions(request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    found = await _exceptions(request, current)
    # the function answers one row more than the page takes, so that a cut list says so
    return {"exceptions": found[:_SHOWN], "more": len(found) > _SHOWN}


@admin_transfers_router.post("/agency-transfer-exceptions/{exception_id}/resolution", status_code=201)
async def resolve_transfer_exception(exception_id: str, body: ResolutionIn, request: Request,
                                     current: CurrentUser = Depends(require_admin),
                                     stepup: StepUp = Depends(step_up("agency.transfer.exception.resolve"))) -> dict:
    """The owner says whether the transfer was this invoice's (step-up on agency-transfer-exception:{id} with {invoice,
    agency, amount_minor, currency, reference, outcome, reason, documents}). "Unauthorized" stays either way, and
    `not_this_invoice` leaves an open clearance of the invoice open: the cleared transfer may still be on its way."""
    exception_id = _uuid(exception_id, "Report not found")
    row = next((e for e in await _exceptions(request, current) if e["id"] == exception_id), None)
    if row is None:
        raise AuthError(404, "Report not found", "not_found")
    decision = {"outcome": body.outcome, "reason": signable(body.reason.strip(), "reason"),
                "documents": [d.model_dump() for d in body.documents]}
    grant = stepup.require(f"agency-transfer-exception:{exception_id}", {
        **decision, "documents": signed_documents(body.documents), "invoice": row["invoice_id"], "agency": row["agency_id"],
        "amount_minor": row["amount_minor"], "currency": row["currency"], "reference": row["reference"]})
    await _call(request, grant, "SELECT public.agency_transfer_exception_resolve(%s, %s)", (exception_id, Jsonb(decision)),
                "resolved")
    security_event("agency_transfer_decided", level=20, user_id=current.user.id, invoice_id=row["invoice_id"],
                   exception_id=exception_id, action=body.outcome, client_ip=client_ip(request))
    return {"id": exception_id, "outcome": body.outcome}
