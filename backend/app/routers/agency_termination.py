"""Termination requests (Partner Program 11.16, migration 0120): see app.agency.termination and docs/agency-program.md.

* Agency portal (/api/v1/agency, agency session, CSRF on writes, access 'full'): ask to end one partnership (named by
  the invitation that created it), list its own requests, withdraw an open one.
* Creator dashboard (/api/v1/dashboard/streamers/{streamer}/agency/termination-request): the same for the creator,
  for the creator's OWNER only (a linked account or an administrator is refused). No-store like every dashboard path.
* Administrators (/api/v1/admin/agency-termination-requests): list, read, approve (step-up agency.affiliation.terminate
  on the partnership with the cause the request implies: one passkey, 0070's termination in the same transaction) or
  refuse (step-up agency.termination_request.refuse) with a note.
"""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from psycopg.rows import dict_row

from app.agency.auth import AgencyPrincipal, agency_auth, require_agency
from app.agency.termination import (
    ADMIN_SQL,
    OWN_COLUMNS,
    REFUSALS,
    REQUEST_LIMIT,
    STATES,
    DecisionIn,
    RequestIn,
    iso,
    refusal,
)
from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.service import AuthError
from app.authz.dependencies import StreamerAccess, require_streamer_access
from app.core.errors import ApiError
from app.security.audit import security_event
from app.stepup.actions import StepUp, step_up, uid
from app.stepup.grants import consume

portal_termination_router = APIRouter(prefix="/api/v1/agency", tags=["agency"])
creator_termination_router = APIRouter(prefix="/api/v1/dashboard/streamers/{streamer}/agency/termination-request",
                                       tags=["dashboard"])
admin_termination_router = APIRouter(prefix="/api/v1/admin/agency-termination-requests", tags=["agency"])
CREATOR_LIMIT = ("creator:termination-request", 20, 24 * 3600)  # per creator per day, refused attempts included


def _uuid(value: str, missing: str = "No such partnership or request") -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise AuthError(404, missing, "not_found") from None


# ── the agency ─────────────────────────────────────────────────────────────────────────────────────────────────

@portal_termination_router.post("/invitations/{invitation_id}/termination-request", status_code=201)
async def agency_request_termination(invitation_id: str, body: RequestIn, request: Request,
                                     principal: AgencyPrincipal = Depends(require_agency)) -> dict:
    """Ask HyperChat to end the partnership this invitation created. Nothing changes until an administrator approves;
    the creator is not told. One open request per partnership."""
    invitation_id = _uuid(invitation_id)
    if not await agency_auth(request).limiter.hit_rate_limit(f"agency:{principal.agency_id}", *REQUEST_LIMIT):
        raise AuthError(429, "Too many requests today. Please try again tomorrow.", "rate_limited")
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT * FROM public.agency_termination_request_create_agency(%s, %s, %s)",
                          (principal.account_id, invitation_id, body.reason))
        row = await cur.fetchone()
    if row["o_result"] != "requested":
        raise refusal(row["o_result"])
    security_event("agency_termination_requested", level=20, agency_id=principal.agency_id,
                   termination_request_id=str(row["o_request_id"]), reason="agency", client_ip=client_ip(request))
    return {"request": {"id": str(row["o_request_id"]), "invitation_id": invitation_id, "state": "open",
                        "reason": body.reason, "created_at": row["o_created_at"].isoformat(), "closed_at": None}}


@portal_termination_router.get("/termination-requests")
async def agency_list_termination_requests(request: Request,
                                           principal: AgencyPrincipal = Depends(require_agency)) -> dict:
    """This agency's own requests (never a creator's), newest first: the state, its own reason and the dates."""
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"""
            SELECT {OWN_COLUMNS}, i.id::text AS invitation_id
            FROM public.agency_termination_requests t JOIN public.agency_affiliations f ON f.id = t.affiliation_id
            JOIN public.agency_invitations i ON i.id = f.invitation_id
            WHERE f.agency_id = %s AND t.side = 'agency' ORDER BY t.created_at DESC, t.id LIMIT 100
        """, (principal.agency_id,))
        return {"requests": [iso(r) for r in await cur.fetchall()]}


@portal_termination_router.post("/termination-requests/{request_id}/withdraw")
async def agency_withdraw_termination_request(request_id: str, request: Request,
                                              principal: AgencyPrincipal = Depends(require_agency)) -> dict:
    request_id = _uuid(request_id)
    async with request.app.state.db.connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT public.agency_termination_request_withdraw(%s, %s, %s::uuid)",
                          (request_id, principal.account_id, None))
        result = (await cur.fetchone())[0]
    if result != "withdrawn":
        raise refusal(result)
    security_event("agency_termination_withdrawn", level=20, agency_id=principal.agency_id, termination_request_id=request_id,
                   reason="agency", client_ip=client_ip(request))
    return {"id": request_id, "state": "withdrawn"}


# ── the creator (its owner only) ───────────────────────────────────────────────────────────────────────────────

def _owner_only(access: StreamerAccess) -> None:
    if access.via != "owner":
        raise AuthError(403, "Only the creator's owner can ask to end a partnership", "owner_only", code="owner_only")


_CREATOR_FROM = """
    FROM public.agency_termination_requests t JOIN public.agency_affiliations f ON f.id = t.affiliation_id
    JOIN public.user_signups g ON g.id = f.signup_id WHERE g.streamer_id = %s AND t.side = 'creator'
"""


def _api_refusal(result: str) -> tuple[int, str, str]:
    return REFUSALS.get(result, REFUSALS["bad_request"])


@creator_termination_router.get("")
async def creator_get_termination_request(request: Request,
                                          access: StreamerAccess = Depends(require_streamer_access)) -> dict:
    """The creator's own latest request about its partnership, or null."""
    _owner_only(access)
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"SELECT {OWN_COLUMNS} {_CREATOR_FROM} ORDER BY t.created_at DESC, t.id LIMIT 1",
                          (access.streamer.id,))
        row = await cur.fetchone()
    return {"request": iso(row) if row else None}


@creator_termination_router.post("", status_code=201)
async def creator_request_termination(body: RequestIn, request: Request,
                                      access: StreamerAccess = Depends(require_streamer_access)) -> dict:
    """Ask HyperChat to end the creator's partnership with its agency. The creator keeps its account, donations and
    normal operation; the agency is not told; nothing changes until an administrator approves."""
    _owner_only(access)
    if not await request.app.state.auth.repo.hit_rate_limit(f"creator:{access.streamer.id}", *CREATOR_LIMIT):
        raise ApiError(429, "Too many requests today. Please try again tomorrow.", "rate_limited")
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT * FROM public.agency_termination_request_create_creator(%s, %s, %s)",
                          (access.current.user.id, access.streamer.id, body.reason))
        row = await cur.fetchone()
    if row["o_result"] == "not_found":
        raise ApiError(404, "This creator has no agency partnership", "no_partnership")
    if row["o_result"] != "requested":
        status, message, code = _api_refusal(row["o_result"])
        raise ApiError(status, message, code)
    security_event("agency_termination_requested", level=20, user_id=access.current.user.id,
                   streamer_id=access.streamer.id, termination_request_id=str(row["o_request_id"]), reason="creator",
                   client_ip=client_ip(request))
    return {"request": {"id": str(row["o_request_id"]), "state": "open", "reason": body.reason,
                        "created_at": row["o_created_at"].isoformat(), "closed_at": None}}


@creator_termination_router.post("/withdraw")
async def creator_withdraw_termination_request(request: Request,
                                               access: StreamerAccess = Depends(require_streamer_access)) -> dict:
    """Withdraw the creator's open request."""
    _owner_only(access)
    async with request.app.state.db.connection() as conn, conn.cursor() as cur:
        await cur.execute(f"SELECT t.id::text {_CREATOR_FROM} AND t.state = 'open'", (access.streamer.id,))
        found = await cur.fetchone()
        if found is None:
            raise ApiError(404, "There is no open request to withdraw", "no_open_request")
        await cur.execute("SELECT public.agency_termination_request_withdraw(%s, %s::uuid, %s)",
                          (found[0], None, access.current.user.id))
        result = (await cur.fetchone())[0]
    if result != "withdrawn":
        status, message, code = _api_refusal(result)
        raise ApiError(status, message, code)
    security_event("agency_termination_withdrawn", level=20, user_id=access.current.user.id,
                   streamer_id=access.streamer.id, termination_request_id=found[0], reason="creator", client_ip=client_ip(request))
    return {"id": found[0], "state": "withdrawn"}


# ── administrators ─────────────────────────────────────────────────────────────────────────────────────────────

async def _admin_row(request: Request, request_id: str) -> dict:
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"{ADMIN_SQL} WHERE t.id = %s", (request_id,))
        row = await cur.fetchone()
    if row is None:
        raise AuthError(404, "Request not found", "not_found")
    return iso(row)


@admin_termination_router.get("")
async def admin_list_termination_requests(request: Request, state: str = "open",
                                          limit: int = Query(50, ge=1, le=200),
                                          offset: int = Query(0, ge=0, le=100_000),
                                          current: CurrentUser = Depends(require_admin)) -> dict:
    """Termination requests, newest first; state: open (default), withdrawn, approved, refused, closed or all."""
    if state != "all" and state not in STATES:
        raise AuthError(400, "state must be one of: all, " + ", ".join(STATES), "bad_state")
    cond, params = ("true", ()) if state == "all" else ("t.state = %s", (state,))
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"{ADMIN_SQL} WHERE {cond} ORDER BY t.created_at DESC, t.id LIMIT %s OFFSET %s",
                          (*params, limit, offset))
        return {"requests": [iso(r) for r in await cur.fetchall()]}


@admin_termination_router.get("/{request_id}")
async def admin_get_termination_request(request_id: str, request: Request,
                                        current: CurrentUser = Depends(require_admin)) -> dict:
    return {"request": await _admin_row(request, _uuid(request_id, "Request not found"))}


async def _decide(request: Request, current: CurrentUser, request_id: str, decision: Literal["approve", "refuse"],
                  note: str, grant) -> None:
    class _Refused(Exception):
        pass
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await consume(cur, grant)
            await cur.execute("SELECT public.agency_termination_request_decide(%s, %s, %s, %s)",
                              (request_id, current.user.id, decision, note))
            result = (await cur.fetchone())[0]
            if result != ("approved" if decision == "approve" else "refused"):
                raise _Refused(result)  # rolls back: the grant stays unspent
    except _Refused as refused:
        if str(refused) == "not_authorized":  # REFUSALS' sentence is the requester's
            raise AuthError(403, "Only an administrator who is signed in can decide this", "not_authorized") from None
        raise refusal(str(refused)) from None


@admin_termination_router.post("/{request_id}/approve")
async def admin_approve_termination_request(request_id: str, body: DecisionIn, request: Request,
                                            current: CurrentUser = Depends(require_admin),
                                            stepup: StepUp = Depends(step_up("agency.affiliation.terminate"))) -> dict:
    """Approve: the partnership ends now (0070's termination, cause agency_request or creator_request, in this same
    transaction). One passkey: step-up agency.affiliation.terminate on the partnership with that cause. Commission
    earned before stays (OD-P5); the creator keeps its account and donations."""
    request_id = _uuid(request_id, "Request not found")
    row = await _admin_row(request, request_id)
    cause = "agency_request" if row["side"] == "agency" else "creator_request"
    grant = stepup.bind(f"agency-affiliation:{uid(row['affiliation_id'])}", {"cause": cause})
    await _decide(request, current, request_id, "approve", body.note, grant)
    security_event("agency_affiliation_terminated", level=20, user_id=current.user.id,
                   affiliation_id=row["affiliation_id"], reason=cause, client_ip=client_ip(request))
    security_event("agency_termination_request_decided", level=20, user_id=current.user.id, termination_request_id=request_id,
                   reason="approved", client_ip=client_ip(request))
    return {"request": await _admin_row(request, request_id)}


@admin_termination_router.post("/{request_id}/refuse")
async def admin_refuse_termination_request(request_id: str, body: DecisionIn, request: Request,
                                           current: CurrentUser = Depends(require_admin),
                                           stepup: StepUp = Depends(
                                               step_up("agency.termination_request.refuse"))) -> dict:
    """Refuse: the partnership continues unchanged. Step-up agency.termination_request.refuse on the request."""
    request_id = _uuid(request_id, "Request not found")
    await _admin_row(request, request_id)
    grant = stepup.bind(f"agency-termination-request:{uid(request_id)}", {})
    await _decide(request, current, request_id, "refuse", body.note, grant)
    security_event("agency_termination_request_decided", level=20, user_id=current.user.id, termination_request_id=request_id,
                   reason="refused", client_ip=client_ip(request))
    return {"request": await _admin_row(request, request_id)}
