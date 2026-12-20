"""Monthly financial reports and agency statements (features 7.9 and 12.6, migration 9021; owner Q-13).

INFORMATION ONLY: nothing here moves, approves, exports or pays money, and no report is an invoice. The database makes
and stores every figure (canonical JSON and CSV, each with its SHA-256); these routes only ask and serve. The site
builds any PDF from the stored version and prints its report id, version and hash.

* Administrators: list, read, ask for a custom range of completed Asia/Kolkata days, and correct the newest version
  (a NEW version; recorded owner account, passkey `report.correct`, reason). Reports are off until the database owner
  switches them on: 409.
* An agency: its own statements only (the session's agency, never a client value). The portal's restricted allow-list
  includes these two reads; the database limits a restricted agency to periods that began before its closure.
"""

import uuid
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field, StrictStr, model_validator

from app.agency.auth import AgencyPrincipal, require_agency
from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.service import AuthError
from app.security.audit import security_event
from app.stepup.actions import StepUp, step_up, uid
from app.stepup.grants import StepUpRequired, consume

admin_reports_router = APIRouter(prefix="/api/v1/admin/reports", tags=["reports"])
agency_statements_router = APIRouter(prefix="/api/v1/agency/statements", tags=["agency"])
NO_STORE = {"Cache-Control": "no-store"}
_REFUSALS = {
    "not_authorized": (403, "Only an active administrator can do this"),
    "bad_request": (400, "Check the kind, the agency and the dates (at most 366 days)"),
    "not_found": (404, "Report not found"),
    "disabled": (409, "Reports are switched off"),
    "too_early": (409, "Only whole days that ended more than 24 hours ago can be reported"),
    "not_reconciled": (409, "The figures do not reconcile with the ledger: nothing was stored and an alert was raised"),
    "opening_mismatch": (409, "The opening figures differ from the previous month's closing: an alert was raised"),
    "owner_unset": (409, "No owner account is recorded"),
    "owner_inactive": (409, "The recorded owner account is not an active administrator"),
    "not_owner": (403, "Only the recorded owner can correct a report"),
    "not_latest": (409, "Only the newest version of a report can be corrected"),
    "step_up_required": (403, "Approve this correction with your passkey"),
}


class RangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    kind: Literal["platform", "agency"]
    agency_id: uuid.UUID | None = None
    from_date: date = Field(alias="from")
    to_date: date = Field(alias="to")

    @model_validator(mode="after")
    def _scope(self):
        if (self.kind == "agency") != (self.agency_id is not None):
            raise ValueError("agency_id belongs to an agency report only")
        if self.to_date < self.from_date:
            raise ValueError("to must not be before from")
        return self


class CorrectionIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: StrictStr = Field(min_length=10, max_length=500)


def _refusal(result: str) -> AuthError:
    status, message = _REFUSALS.get(result, _REFUSALS["bad_request"])
    return AuthError(status, message, result)


def _uuid(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise AuthError(404, "Report not found", "not_found") from None


def _plain(row: dict) -> dict:
    """A definer row as JSON: the o_ prefix dropped, dates and ids as text."""
    out = {}
    for key, value in row.items():
        if key == "o_result":
            continue
        name = {"o_report": "report_id", "o_agency": "agency_id", "o_data": "data_json", "o_csv": "csv"}.get(key, key[2:])
        if isinstance(value, uuid.UUID):
            value = str(value)
        out[name] = value.isoformat() if hasattr(value, "isoformat") else value
    return out


async def _rows(request: Request, sql: str, args: tuple) -> list[dict]:
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql, args)
        return await cur.fetchall()


def _answer(body: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers=NO_STORE)


# ── administrators ─────────────────────────────────────────────────────────────────────────────────────────────

@admin_reports_router.get("")
async def list_reports(request: Request, kind: Literal["platform", "agency"] | None = None,
                       agency_id: uuid.UUID | None = None, limit: int = Query(50, ge=1, le=200),
                       offset: int = Query(0, ge=0, le=100000),
                       current: CurrentUser = Depends(require_admin)) -> JSONResponse:
    """Stored reports, newest period first: identity and hashes (not the figures)."""
    rows = await _rows(request, "SELECT * FROM public.report_admin_list(%s, %s, %s, %s, %s)",
                       (current.user.id, kind, agency_id, limit, offset))
    if rows and rows[0]["o_result"] != "ok":
        raise _refusal(rows[0]["o_result"])
    return _answer({"reports": [_plain(r) for r in rows]})


@admin_reports_router.get("/{report_id}")
async def get_report(report_id: str, request: Request, current: CurrentUser = Depends(require_admin)) -> JSONResponse:
    """One version: the stored JSON and CSV text exactly as hashed."""
    rows = await _rows(request, "SELECT * FROM public.report_admin_get(%s, %s)", (current.user.id, _uuid(report_id)))
    if rows[0]["o_result"] != "ok":
        raise _refusal(rows[0]["o_result"])
    return _answer({"report": _plain(rows[0])})


@admin_reports_router.post("", status_code=201)
async def request_report(body: RangeIn, request: Request,
                         current: CurrentUser = Depends(require_admin)) -> JSONResponse:
    """A report for a range of completed Asia/Kolkata days. The same range again answers the stored version (200)."""
    rows = await _rows(request, "SELECT * FROM public.report_request_range(%s, %s, %s, %s, %s)",
                       (current.user.id, body.kind, body.agency_id, body.from_date, body.to_date))
    row = rows[0]  # a refusal is a result code, committed: its alert must survive
    if row["o_result"] not in ("created", "exists"):
        raise _refusal(row["o_result"])
    if row["o_result"] == "created":
        security_event("report_created", level=20, user_id=current.user.id, report_id=str(row["o_report"]),
                       client_ip=client_ip(request))
    return _answer({"result": row["o_result"], "report_id": str(row["o_report"]), "version": row["o_version"]},
                   201 if row["o_result"] == "created" else 200)


@admin_reports_router.post("/{report_id}/correct")
async def correct_report(report_id: str, body: CorrectionIn, request: Request,
                         current: CurrentUser = Depends(require_admin),
                         stepup: StepUp = Depends(step_up("report.correct"))) -> JSONResponse:
    """Make a corrected NEW version from the ledger as it is now (step-up report.correct on report:{id}; the recorded
    owner only). The older versions stay. The same figures again create nothing."""
    report_id = _uuid(report_id)
    target = f"report:{uid(report_id)}"
    grant = stepup.bind(target, {})
    if grant is None:  # required whatever the enforcement state says: this rewrites what a month is reported as
        raise StepUpRequired("report.correct", target, {})

    class _Refused(Exception):
        pass
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), \
                conn.cursor(row_factory=dict_row) as cur:
            await consume(cur, grant)
            await cur.execute("SELECT * FROM public.report_correct(%s, %s)", (report_id, body.reason))
            row = await cur.fetchone()
            if row["o_result"] not in ("corrected", "unchanged", "not_reconciled"):
                raise _Refused(row["o_result"])  # rolls back: the grant stays unspent
    except _Refused as refused:
        raise _refusal(str(refused)) from None
    if row["o_result"] == "not_reconciled":  # committed, so that its alert is kept
        raise _refusal("not_reconciled")
    security_event("report_corrected", level=20, user_id=current.user.id, report_id=str(row["o_report"]),
                   client_ip=client_ip(request))
    return _answer({"result": row["o_result"], "report_id": str(row["o_report"]), "version": row["o_version"]})


# ── the agency's own statements ────────────────────────────────────────────────────────────────────────────────

@agency_statements_router.get("")
async def list_statements(request: Request, limit: int = Query(50, ge=1, le=200),
                          offset: int = Query(0, ge=0, le=100000),
                          principal: AgencyPrincipal = Depends(require_agency)) -> JSONResponse:
    """This agency's statements, newest period first."""
    rows = await _rows(request, "SELECT * FROM public.agency_statement_list(%s, %s, %s)",
                       (principal.agency_id, limit, offset))
    return _answer({"statements": [_plain(r) for r in rows]})


@agency_statements_router.get("/{report_id}")
async def get_statement(report_id: str, request: Request,
                        principal: AgencyPrincipal = Depends(require_agency)) -> JSONResponse:
    """One statement: the stored JSON and CSV. Another agency's, an unknown one and one outside this agency's access
    answer exactly the same 404."""
    rows = await _rows(request, "SELECT * FROM public.agency_statement_get(%s, %s)",
                       (principal.agency_id, _uuid(report_id)))
    if not rows:
        raise AuthError(404, "Report not found", "not_found")
    return _answer({"statement": _plain(rows[0])})
