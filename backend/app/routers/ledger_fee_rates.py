"""Changing one creator's platform fee (7.12, L-FEE-1; app.ledger.fee_rates makes the database calls).

  POST /api/v1/admin/ledger/creators/{streamer_id}/fee-rates   {"fee_bp": 0-10000, "effective_from": time | null, "reason"}
       Step-up creator.fee_rate.set on creator:{id} with {fee_bp, effective_from, reason}, required even in draft (as
       0082). The route changes nothing unless the database itself carries migration 0102's protections (its own
       passkey and 366-day rules, gate P-3): they are read from the catalog in every change's own transaction, before
       the grant is used. Missing, changed or unreadable: 503 fee_protections_unverified.
       effective_from null = now; at most 366 days (of 24 hours) ahead. Prospective only: a donation keeps
       the fee in force when it was created, so no existing donation changes. No money moves.

The rate history has no read here: hyperchat_app may not read the rate table and no definer returns it yet (that needs
a migration). Owner condition L-FEE-2: V1's custom rates are verified before any rate is set on live data.
"""

import logging
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Request, Response
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.service import AuthError
from app.ledger.fee_rates import PROTECTED, fee_protections, set_creator_rate
from app.security.audit import security_event
from app.stepup.actions import StepUp, step_up, uid
from app.stepup.grants import StepUpRequired, consume

log = logging.getLogger("hyperchat.ledger")
router = APIRouter(prefix="/api/v1/admin/ledger/creators", tags=["ledger"])
ACTION = "creator.fee_rate.set"
MAX_AHEAD = timedelta(days=366)  # 0102's 8784 hours; a schedule is never rewritten: a mistyped year blocks the creator
_REFUSALS = {
    "not_authorized": (403, "Only an active administrator can change a creator's platform fee"),
    "invalid_rate": (400, "fee_bp must be 0-10000"),
    "reason_required": (400, "reason must be 10-500 characters"),
    "effective_in_past": (409, "effective_from must not be in the past"),
    "effective_too_far": (400, "effective_from must be within 366 days"),
    "not_found": (404, "Creator not found"),
    "not_after_latest": (409, "effective_from must be after the creator's newest rate"),
    "unchanged": (409, "The creator's newest rate already has this fee"),
    "fee_protections_unverified": (503, "Platform fees cannot be changed: the database's protections are not confirmed"),
    "unknown_answer": (503, "The fee was not changed: the database gave an answer this release does not know"),
}


class FeeRateIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    fee_bp: StrictInt = Field(ge=0, le=10000)
    effective_from: datetime | None = None
    # one line: a control character cannot be approved with a passkey (app.stepup.canonical)
    reason: StrictStr = Field(min_length=10, max_length=500, pattern=r"^[^\x00-\x1f]+$")


class _Refused(Exception):
    pass


def _refuse(code: str) -> AuthError:
    status, message = _REFUSALS[code]
    return AuthError(status, message, code, code)


@router.post("/{streamer_id}/fee-rates", status_code=201)
async def set_fee_rate(streamer_id: str, body: FeeRateIn, request: Request, response: Response,
                       current: CurrentUser = Depends(require_admin),
                       stepup: StepUp = Depends(step_up(ACTION))) -> dict:
    """Set a creator's platform fee from now or a future time (at most 366 days ahead). Needs a passkey grant for
    exactly this creator, fee, time and reason, even while step-up enforcement is draft."""
    streamer = uid(streamer_id)
    if streamer is None:
        raise _refuse("not_found")
    when = body.effective_from
    if when is not None and when.tzinfo is None:
        raise AuthError(400, "effective_from needs a time zone", "bad_request")
    if when is not None and when < datetime.now(UTC):
        raise _refuse("effective_in_past")
    if when is not None and when > datetime.now(UTC) + MAX_AHEAD:
        raise _refuse("effective_too_far")
    # exactly the text the database function hashes
    iso = when and when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    target, params = f"creator:{streamer}", {"fee_bp": body.fee_bp, "effective_from": iso, "reason": body.reason}
    grant = stepup.bind(target, params)
    protected = False
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), \
                conn.cursor(row_factory=dict_row) as cur:
            state = await fee_protections(cur)
            if state != PROTECTED:
                log.error("fee change refused: database protections %s", state)
                raise _Refused("fee_protections_unverified")
            protected = True
            if grant is None:  # a grant is required even while enforcement is draft (as 0082)
                raise StepUpRequired(ACTION, target, params)
            await consume(cur, grant)
            result, rate_id = await set_creator_rate(cur, streamer, body.fee_bp, when, body.reason, current.user.id)
            if result == "step_up_required":  # 0102's own answer, should the grant not have reached the database
                raise StepUpRequired(ACTION, target, params)
            if result != "set" or rate_id is None:  # rolled back: the grant stays unspent
                raise _Refused(result if result in _REFUSALS else "unknown_answer")
    except _Refused as refused:
        raise _refuse(str(refused)) from None
    except Exception as exc:
        if protected:
            raise
        log.error("fee change refused: database protections unreadable (%s)", type(exc).__name__)
        raise _refuse("fee_protections_unverified") from None  # no proof, no change
    security_event("ledger_creator_fee_rate_set", level=20, user_id=current.user.id, streamer_id=streamer,
                   client_ip=client_ip(request))
    response.headers["Cache-Control"] = "no-store"
    return {"rate_id": rate_id, "streamer_id": streamer, "fee_bp": body.fee_bp, "effective_from": iso}
