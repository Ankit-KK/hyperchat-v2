"""Automated settlement sync (A5, migration 0099): the admin's view and manual trigger. No provider call runs here.

  POST /api/v1/admin/ledger/settlements/sync   {"provider": "razorpay" | "stripe" | "all"}
       Step-up ledger.settlement.sync on settlement-sync:{provider}, required even in draft (0082's rule). It only
       RECORDS a request; the sync unit (python -m app.ledger.settlement_sync, hyperchat_settle) picks it up on its next
       pass (within 15 minutes) and runs a READ-ONLY sync. Nothing is paid, refunded, settled or transferred.
  POST /api/v1/admin/ledger/settlements/sync/switch   {"provider", "enabled", "reason"} (migration 0131)
       Step-up ledger.settlement.sync.switch on settlement-sync-switch:{provider}, required even in draft. OWNER ONLY:
       the database takes the grant's user and refuses anyone but the owner's named account (0090's approval policy).
       The switch is authoritative: the sync unit cannot start, apply or report for a provider that is off. Off by
       default; the history is append-only.
  GET  /api/v1/admin/ledger/settlements/sync   per provider: last success, watermark, last run, outcome and error code,
       stale, request pending, discrepancies in 30 days, and (0131) the switch, the credentials the unit last reported
       (present, missing or unknown), running, failed and never_run; and the newest discrepancies (at most 1000).
"""

from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from pydantic import BaseModel, Field, StrictStr

from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.service import AuthError
from app.security.audit import security_event
from app.stepup.actions import StepUp, step_up
from app.stepup.grants import StepUpRequired, consume

router = APIRouter(prefix="/api/v1/admin/ledger/settlements", tags=["ledger"])
NO_STORE = {"Cache-Control": "no-store"}
ACTION = "ledger.settlement.sync"
SWITCH_ACTION = "ledger.settlement.sync.switch"
_REFUSALS = {
    "bad_request": (400, "Check the request"),
    "not_authorized": (403, "Only an active administrator can request a settlement sync"),
    "step_up_required": (403, "Approve this action with your passkey"),
    "disabled": (409, "Settlement sync is switched off for this provider"),
}
_SWITCH_REFUSALS = {
    "bad_request": (400, "Check the request"),
    "step_up_required": (403, "Approve this action with your passkey"),
    "not_authorized": (403, "Sign in again and approve this action with your passkey"),
    "owner_unset": (409, "The owner account is not recorded yet"),
    "owner_inactive": (403, "The owner account is not an active administrator"),
    "not_owner": (403, "Only the owner can switch the settlement sync"),
}


class SyncRequest(BaseModel):
    provider: Literal["razorpay", "stripe", "all"]


class SwitchRequest(BaseModel):
    provider: Literal["razorpay", "stripe"]
    enabled: bool
    reason: StrictStr = Field(min_length=10, max_length=500)  # the database also requires it trimmed


class _Refused(Exception):
    pass


@router.post("/sync")
async def request_sync(body: SyncRequest, request: Request, current: CurrentUser = Depends(require_admin),
                       stepup: StepUp = Depends(step_up(ACTION))):
    target, params = f"settlement-sync:{body.provider}", {"provider": body.provider}
    grant = stepup.bind(target, params)
    if grant is None:  # a grant is required even while enforcement is draft (as 0082)
        raise StepUpRequired(ACTION, target, params)
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), \
                conn.cursor(row_factory=dict_row) as cur:
            await consume(cur, grant)
            await cur.execute("SELECT public.ledger_settlement_sync_request(%s) AS r", (body.provider,))
            result = (await cur.fetchone())["r"]
            if result.get("result") != "requested":
                raise _Refused  # rolled back: the grant stays unspent
    except _Refused:
        if result.get("result") == "already_requested":
            return JSONResponse(result, headers=NO_STORE)
        status, message = _REFUSALS.get(result.get("result"), (500, "The request was refused"))
        code = str(result.get("result"))
        raise AuthError(status, message, code, code) from None
    security_event("ledger_settlement_sync_requested", level=20, user_id=current.user.id, provider=body.provider,
                   client_ip=client_ip(request))
    return JSONResponse(result, status_code=202, headers=NO_STORE)


@router.post("/sync/switch")
async def switch_sync(body: SwitchRequest, request: Request, current: CurrentUser = Depends(require_admin),
                      stepup: StepUp = Depends(step_up(SWITCH_ACTION))):
    target = f"settlement-sync-switch:{body.provider}"
    params = {"provider": body.provider, "enabled": body.enabled, "reason": body.reason}
    grant = stepup.bind(target, params)
    if grant is None:  # a grant is required even while enforcement is draft (as 0082)
        raise StepUpRequired(SWITCH_ACTION, target, params)
    result: dict = {}
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), \
                conn.cursor(row_factory=dict_row) as cur:
            await consume(cur, grant)
            await cur.execute("SELECT public.ledger_settlement_sync_switch_set(%s, %s, %s) AS r",
                              (body.provider, body.enabled, body.reason))
            result = (await cur.fetchone())["r"]
            if result.get("result") != "set":
                raise _Refused  # rolled back: the grant stays unspent
    except _Refused:
        if result.get("result") == "unchanged":
            return JSONResponse(result, headers=NO_STORE)
        status, message = _SWITCH_REFUSALS.get(result.get("result"), (500, "The request was refused"))
        code = str(result.get("result"))
        raise AuthError(status, message, code, code) from None
    security_event("ledger_settlement_sync_switched", level=30, user_id=current.user.id, provider=body.provider,
                   enabled=body.enabled, client_ip=client_ip(request))
    return JSONResponse(result, headers=NO_STORE)


@router.get("/sync")
async def sync_status(request: Request, provider: Literal["razorpay", "stripe"] | None = Query(None),
                      current: CurrentUser = Depends(require_admin)):
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT o_provider AS provider, o_last_success_at AS last_success_at, o_watermark AS watermark, "
                          "o_last_run_at AS last_run_at, o_last_outcome AS last_outcome, o_last_error AS last_error, "
                          "o_stale AS stale, o_request_pending AS request_pending, "
                          "o_discrepancies_30d AS discrepancies_30d, o_enabled AS enabled, "
                          "o_enabled_changed_at AS enabled_changed_at, o_credentials AS credentials, "
                          "o_credentials_reported_at AS credentials_reported_at, o_running AS running, "
                          "o_failed AS failed, o_never_run AS never_run "
                          "FROM public.ledger_settlement_sync_overview()")
        providers = await cur.fetchall()
        await cur.execute("SELECT o_id AS id, o_provider AS provider, o_settlement_ref AS settlement_ref, "
                          "o_line_ref AS line_ref, o_code AS code, o_reported_minor AS reported_minor, "
                          "o_computed_minor AS computed_minor, o_detected_at AS detected_at, "
                          "o_reported_currency AS reported_currency, o_computed_currency AS computed_currency, "
                          "o_amount_kind AS amount_kind, o_currency_status AS currency_status "
                          "FROM public.ledger_settlement_discrepancies_list(%s)", (provider,))
        discrepancies = await cur.fetchall()
    return JSONResponse(jsonable_encoder({"providers": providers, "discrepancies": discrepancies}), headers=NO_STORE)
