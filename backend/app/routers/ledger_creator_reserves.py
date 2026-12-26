"""Creator reserves, adjustments and the confirmation after a restore (migration 0125). SHADOW: nothing here pays anyone.

  GET  /api/v1/admin/ledger/reserves                          every reserve in force, the earliest review date first
  GET  /api/v1/admin/ledger/creators/{streamer_id}/reserves   one creator's, with every step
  POST /api/v1/admin/ledger/creators/{streamer_id}/reserves   sets, changes or releases one. Step-up ledger.creator.reserve
  GET  /api/v1/admin/ledger/creators/{streamer_id}/adjustments
  POST /api/v1/admin/ledger/creators/{streamer_id}/adjustments   Step-up ledger.creator.adjustment. The same request again
       answers already_recorded (200) and writes nothing. With `resolves` it decides on a write-off that was too high
  GET  /api/v1/admin/ledger/creators/{streamer_id}/reserve-preview   held and payable now and with another amount
  GET  /api/v1/admin/ledger/creators/{streamer_id}/reinstatements   the notes on debts that stand again, and what is owed now
  GET  /api/v1/admin/payouts/restore-confirmation             what the recorded owner confirms, and whether it is confirmed
  POST /api/v1/admin/payouts/restore-confirmation             Step-up ledger.payout.restore_confirm

The database definers decide every rule. A passkey of the recorded owner is required even in draft (0082's rule) and
names every stored value; the actor is the grant's user, never a value the client sends (SEC-09).
"""

import hashlib
import json
from datetime import UTC, date
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, model_validator

from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.service import AuthError
from app.routers.admin_ledger import _creator, _no_store
from app.security.audit import security_event
from app.stepup.actions import StepUp, step_up
from app.stepup.grants import StepUpRequired, consume

router = APIRouter(prefix="/api/v1/admin", tags=["ledger"], dependencies=[Depends(_no_store)])
NO_STORE = {"Cache-Control": "no-store"}
RESERVE_ACTION, ADJUST_ACTION, CONFIRM_ACTION = ("ledger.creator.reserve", "ledger.creator.adjustment",
                                                 "ledger.payout.restore_confirm")

_REFUSALS = {
    "bad_request": (400, "Check the values, the review date and the page size"),
    "not_authorized": (403, "Only an administrator who is signed in can read this"),
    "not_found": (404, "Creator not found"),
    "previous_mismatch": (409, "This reserve was changed meanwhile: load it again"),
    "wrong_step": (409, "Only a reserve in force can be changed or released, and only one per kind can be in force"),
    "unchanged": (409, "Nothing would change"),
    "evidence_conflict": (409, "This reference is recorded with another file, or this file with another reference"),
    "evidence_already_used": (409, "An adjustment with this evidence exists. If this is a further one, name the newest"),
    "earlier_mismatch": (409, "The adjustment named is not the newest one with this evidence"),
    "above_outstanding": (409, "A write-off cannot be larger than what the creator owes"),
    "deduction_mismatch": (409, "The adjustment named is not an earlier deduction of this creator"),
    "above_deduction": (409, "Together with earlier credits and write-offs this is more than the deduction"),
    "restore_unconfirmed": (409, "This waits until the owner has confirmed the payout records of this database"),
    "already_confirmed": (409, "An original time can only be entered before the confirmation after a restore"),
    "time_mismatch": (409, "The original time is in the future, or not later than the step before it"),
    "earlier_payout_open": (409, "A payout of this creator is still open: export, reject or expire it first"),
    "payouts_stopped": (409, "This creator's payouts are stopped, and a write-off or a decision on one with them"),
    "write_off_mismatch": (409, "The record named is not an earlier write-off of this creator"),
    "earlier_write_off_first": (409, "An earlier write-off was too high as well: decide on that one first"),
    "above_unresolved": (409, "This is more than what is still too much of the write-off"),
    "above_platform_share": (409, "A fee waiver cannot be larger than the platform's share"),
    "database_unknown": (409, "This database cannot be identified, so it cannot be confirmed"),
    "database_changed": (409, "This is another database than the one you looked at: load it again"),
    "records_incomplete": (409, "A reserve or adjustment is missing or changed: compare with the last copy"),
    "records_changed": (409, "A reserve or adjustment was recorded meanwhile: load it again"),
    "owner_unset": (409, "No owner account is recorded yet"),
    "owner_inactive": (409, "The recorded owner account is not an active administrator"),
    "not_owner": (403, "Only the recorded owner account can do this"),
    "step_up_required": (403, "Approve this action with your passkey"),
    "busy": (503, "A payout action or a payment update is in progress: try again in a moment"),
}

_TEXT = r"^[^\x00-\x1f\x7f-\x9f]+$"
_Id = Annotated[StrictInt, Field(ge=1, le=2**53 - 1)]
_Count = Annotated[StrictInt, Field(ge=0, le=2**53 - 1)]
_Sentence = Annotated[str, Field(min_length=10, max_length=500, pattern=_TEXT)]
_Reference = Annotated[str, Field(min_length=1, max_length=500, pattern=_TEXT)]
_Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_Limit = Annotated[int, Query(ge=1, le=200)]
_Offset = Annotated[int, Query(ge=0, le=100_000)]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)  # as the definers' btrim


def _utc(value) -> str | None:
    """As the definers sign it."""
    return value and value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class ReserveIn(_Body):
    """One step of a reserve. `rate_bp` holds that part of every donation that arrives after the step;
    `amount_inr_paise` holds money that had already arrived, never later earnings."""
    kind: Literal["amount", "rate"]
    step: Literal["imposed", "changed", "released"]
    previous: _Id | None  # the step this one follows; null for the creator's first
    amount_inr_paise: Annotated[StrictInt, Field(ge=1, le=9_999_999_999_999)] | None = None
    rate_bp: Annotated[StrictInt, Field(ge=1, le=10_000)] | None = None
    reason: _Sentence  # internal
    creator_text: _Sentence | None = None  # what the creator reads
    release_condition: _Sentence | None = None
    review_on: date | None = None
    evidence_ref: _Reference
    evidence_sha256: _Sha256
    recorded_at: AwareDatetime | None = None  # only for a step lost in a restore, before the confirmation

    @model_validator(mode="after")
    def _values_of_the_step(self):
        told = (self.creator_text, self.release_condition, self.review_on)
        value, other = ((self.amount_inr_paise, self.rate_bp) if self.kind == "amount"
                        else (self.rate_bp, self.amount_inr_paise))
        if other is not None or (any(v is not None for v in (*told, value)) if self.step == "released"
                                 else any(v is None for v in (*told, value))):
            raise ValueError("a release has no values; every other step has a value, the creator's text, the release "
                             "condition and a review date")
        return self


class DebtIn(_Body):
    kind: Literal["donation", "adjustment"]
    id: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[0-9a-f-]+$")]
    amount: Annotated[StrictInt, Field(ge=1, le=9_999_999_999_999)]


class CoversIn(_Body):
    """What a lost write-off covered, as the register holds it."""
    debts: Annotated[list[DebtIn], Field(min_length=1, max_length=1000)]
    held_back: Annotated[list[UUID], Field(max_length=100_000)]


class AdjustmentIn(_Body):
    """A write-off that was too high (`written_off_too_much` in the list) is resolved with `resolves`: usually a deduction, so
    an amount below 0. Only then the kind may be left out. Leaving the money with the creator needs kind `write_off_left`
    and the exact amount."""
    kind: Literal["adjustment", "fee_waiver", "write_off", "write_off_left"] | None = None
    amount_inr_paise: Annotated[StrictInt, Field(ge=-9_999_999_999_999, le=9_999_999_999_999)]
    reason: _Sentence
    evidence_ref: _Reference
    evidence_sha256: _Sha256
    follows: _Id | None = None  # a further adjustment on the same evidence names the newest one with it
    undoes: _Id | None = None  # a credit: the deduction it takes back, which also brings back a fixed reserve on that money
    resolves: _Id | None = None  # the write-off this deduction or this left amount decides on
    recorded_at: AwareDatetime | None = None  # as for a reserve
    covers: CoversIn | None = None  # only with recorded_at, for a write-off

    @model_validator(mode="after")
    def _kind_or_a_deduction(self):
        if self.kind is None:
            if self.resolves is None:
                raise ValueError("kind is required")
            self.kind = "adjustment"
        return self


class ConfirmationIn(_Body):
    """What the owner compared: the values of the GET, and the evidence of the comparison."""
    database: _Sha256
    fingerprint_sha256: _Sha256
    reserve_steps: _Count
    adjustments: _Count
    exports: _Count
    exported_voids: _Count  # voided lines of exported batches
    reason: _Sentence
    evidence_ref: _Reference
    evidence_sha256: _Sha256


_DECIDED_ABOVE = ("More was decided than is too much by today's facts, so the creator may owe a deduction that is no longer "
                  "needed. A credit that names the deduction (`undoes`) takes it back. An amount left moves no money.")


class _Refused(Exception):
    pass


def _refuse(result: dict) -> AuthError:
    code = result["result"]
    status, message = _REFUSALS[code]
    if code == "evidence_already_used":
        message = f"{message} (number {result['ids'][0]})"
    elif code == "payouts_stopped":
        message = f"{message} ({result['reason']})"
    elif code == "earlier_write_off_first":
        message = f"{message} (number {result['id']})"
    elif code == "above_unresolved":
        message = f"{message} ({result['unresolved_inr_paise']} paise)"
    return AuthError(status, message, code, code)


async def _read(request: Request, function: str, *args) -> dict:
    marks = ", ".join(["%s"] * len(args))
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"SELECT o_result, o_data FROM public.{function}({marks})", args)
        row = await cur.fetchone()
    if row["o_result"] != "ok":
        raise _refuse({"result": row["o_result"]})
    return row["o_data"]


async def _record(request: Request, stepup: StepUp, target: str, params: dict, function: str, args: tuple) -> dict:
    grant = stepup.bind(target, params)
    if grant is None:  # required even while enforcement is draft (as 0082)
        raise StepUpRequired(stepup.action, target, params)
    marks = ", ".join(["%s"] * len(args))
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), \
                conn.cursor(row_factory=dict_row) as cur:
            await consume(cur, grant)
            await cur.execute(f"SELECT public.{function}({marks}) AS r", args)
            result = (await cur.fetchone())["r"]
            if result["result"] != "recorded":
                raise _Refused  # rolled back: the grant stays unspent
    except psycopg.errors.LockNotAvailable:
        raise _refuse({"result": "busy"}) from None
    except _Refused:
        if result["result"] != "already_recorded":
            raise _refuse(result) from None
    return result


@router.get("/ledger/reserves")
async def reserves(request: Request, limit: _Limit = 50, offset: _Offset = 0,
                   current: CurrentUser = Depends(require_admin)) -> dict:
    """Every reserve in force, the earliest review date first, with how many are past it (nothing ends by itself).
    `exported_batches`: batches with this creator that were already exported when the step was recorded; the step does not
    change them, so the owner looks at them separately."""
    return await _read(request, "ledger_creator_reserves_list", current.user.id, None, limit, offset)


@router.get("/ledger/creators/{streamer_id}/reserves")
async def creator_reserves(streamer_id: str, request: Request, limit: _Limit = 50, offset: _Offset = 0,
                           current: CurrentUser = Depends(require_admin)) -> dict:
    """The creator's reserves in force and every step, newest first; what is held and payable now; and, for a fixed amount, each
    event since it was set that can have made it smaller or larger."""
    return await _read(request, "ledger_creator_reserves_list", current.user.id, _creator(streamer_id), limit, offset)


@router.get("/ledger/creators/{streamer_id}/reserve-preview")
async def reserve_preview(streamer_id: str, request: Request,
                          amount_inr_paise: Annotated[int, Query(ge=1, le=9_999_999_999_999)],
                          current: CurrentUser = Depends(require_admin)) -> dict:
    """What a fixed amount would hold and leave payable, beside what it is now. Writes nothing."""
    return await _read(request, "ledger_creator_reserve_preview", current.user.id, _creator(streamer_id),
                       amount_inr_paise)


@router.get("/ledger/creators/{streamer_id}/reinstatements")
async def creator_reinstatements(streamer_id: str, request: Request, limit: _Limit = 50, offset: _Offset = 0,
                                 current: CurrentUser = Depends(require_admin)) -> dict:
    """Notes on debts that stand again because the donation that covered them was rejected. A note moves no money, and
    the notes are never added up: `owed_now_inr_paise` comes from the balance."""
    data = await _read(request, "ledger_creator_reinstatements_list", current.user.id, _creator(streamer_id), limit, offset)
    return data | {"text": "This note moves no money."}


@router.post("/ledger/creators/{streamer_id}/reserves", status_code=201)
async def record_reserve(streamer_id: str, body: ReserveIn, request: Request,
                         current: CurrentUser = Depends(require_admin),
                         stepup: StepUp = Depends(step_up(RESERVE_ACTION))):
    """The answer lists the batches with this creator that are already exported: they stay as they are."""
    creator = _creator(streamer_id)
    params = body.model_dump(mode="json") | {"recorded_at": _utc(body.recorded_at)}
    result = await _record(request, stepup, f"creator-reserve:{creator}", params, "ledger_creator_reserve_record",
                           (creator, body.kind, body.step, body.previous, body.amount_inr_paise, body.rate_bp, body.reason,
                            body.creator_text, body.release_condition, body.review_on, body.evidence_ref,
                            body.evidence_sha256, body.recorded_at))
    security_event("ledger_creator_reserve_recorded", level=20, user_id=current.user.id, streamer_id=creator,
                   step=body.step, client_ip=client_ip(request))
    return JSONResponse(result, status_code=201, headers=NO_STORE)


@router.get("/ledger/creators/{streamer_id}/adjustments")
async def creator_adjustments(streamer_id: str, request: Request, limit: _Limit = 50, offset: _Offset = 0,
                              current: CurrentUser = Depends(require_admin)) -> dict:
    """`written_off_too_much`: write-offs that were too high, the oldest first. The first open one carries the two `ways` to
    decide on it; the deduction is the default, leaving the money is always the owner's own choice."""
    data = await _read(request, "ledger_creator_adjustments_list", current.user.id, _creator(streamer_id), limit, offset)
    for w in data["written_off_too_much"]:
        if w["decided_above_inr_paise"]:
            w["text"] = _DECIDED_ABOVE
    first = next((w for w in data["written_off_too_much"] if w["unresolved_inr_paise"]), None)
    if first:
        first["ways"] = [
            {"way": "deduct", "default": True, "kind": "adjustment", "amount_inr_paise": -first["unresolved_inr_paise"]},
            {"way": "leave", "default": False, "kind": "write_off_left", "amount_inr_paise": first["unresolved_inr_paise"]}]
    return data


@router.post("/ledger/creators/{streamer_id}/adjustments", status_code=201)
async def record_adjustment(streamer_id: str, body: AdjustmentIn, request: Request,
                            current: CurrentUser = Depends(require_admin),
                            stepup: StepUp = Depends(step_up(ADJUST_ACTION))):
    creator = _creator(streamer_id)
    covers = body.covers and json.dumps(body.covers.model_dump(mode="json"), separators=(",", ":"))
    params = body.model_dump(mode="json", exclude={"covers"}) | {
        "currency": "INR", "recorded_at": _utc(body.recorded_at),
        "covers_sha256": covers and hashlib.sha256(covers.encode()).hexdigest()}
    result = await _record(request, stepup, f"creator-adjustment:{creator}", params, "ledger_shadow_adjustment_record",
                           (creator, body.kind, body.amount_inr_paise, body.reason, body.evidence_ref,
                            body.evidence_sha256, body.follows, body.undoes, body.recorded_at, covers, body.resolves))
    if result["result"] == "already_recorded":
        return JSONResponse(result, headers=NO_STORE)
    security_event("ledger_creator_adjustment_recorded", level=20, user_id=current.user.id, streamer_id=creator,
                   client_ip=client_ip(request))
    return JSONResponse(result, status_code=201, headers=NO_STORE)


@router.get("/payouts/restore-confirmation")
async def restore_state(request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    return await _read(request, "ledger_payout_restore_state", current.user.id)


@router.post("/payouts/restore-confirmation", status_code=201)
async def confirm_restore(body: ConfirmationIn, request: Request, current: CurrentUser = Depends(require_admin),
                          stepup: StepUp = Depends(step_up(CONFIRM_ACTION))):
    params = body.model_dump(mode="json", exclude={"database"})
    result = await _record(request, stepup, f"payout-restore:{body.database}", params, "ledger_payout_restore_confirm",
                           (body.database, body.fingerprint_sha256, body.reserve_steps, body.adjustments, body.exports,
                            body.exported_voids, body.reason, body.evidence_ref, body.evidence_sha256))
    security_event("ledger_payout_restore_confirmed", level=20, user_id=current.user.id, client_ip=client_ip(request))
    return JSONResponse(result, status_code=201, headers=NO_STORE)
