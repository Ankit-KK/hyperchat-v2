"""Agency creator invitations and affiliation review (Partner Program G03, the email/account half of G04).

Agency side (/api/v1/agency/invitations, agency session): create an invitation bound to the creator's email (the
link is shown once, to the agency, which shares it), list its own invitations with a status only, revoke an open one.
An agency never learns why an invitation closed or anything about another person: a redemption the protection refused
shows as "closed", exactly like any other ineligible one.

Admin side (/api/v1/admin/agency-affiliations): the queue of ambiguous matches; clearing one (step-up
agency.affiliation.clear) moves it to pending_identity, refusing it closes it. No affiliation can become active in this
revision (the KYC identity check, G7, is not built).

The redemption itself (agency_invitation_redeem) is a database function for the creator application flow; POST
/api/v1/public/signups does not call it yet (CR-07 integration waits for owner decisions OD-P1, P2, P3, P6).
"""

import uuid
from datetime import datetime
from typing import Literal

import psycopg
from fastapi import APIRouter, Depends, Query, Request
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from app.agency.auth import AgencyPrincipal, agency_auth, require_agency
from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.service import AuthError
from app.auth.tokens import new_hex_token, sha256_hex
from app.public.signups import EMAIL
from app.security.audit import security_event
from app.stepup.actions import StepUp, step_up, uid
from app.stepup.grants import consume

invitations_router = APIRouter(prefix="/api/v1/agency/invitations", tags=["agency"])
affiliations_router = APIRouter(prefix="/api/v1/admin/agency-affiliations", tags=["agency"])
INVITATION_TTL_DAYS = 14
CREATE_LIMIT = ("agency:invitation-create", 50, 24 * 3600)  # per agency per day
# What an agency sees: never the protection's reason.
_STATUS = """CASE WHEN i.revoked_at IS NOT NULL THEN 'revoked'
                  WHEN i.redeemed_at IS NOT NULL AND f.state = 'refused' THEN 'closed'
                  WHEN i.redeemed_at IS NOT NULL AND f.state = 'terminated' THEN 'terminated'
                  WHEN i.redeemed_at IS NOT NULL THEN 'redeemed'
                  WHEN i.expires_at <= now() THEN 'expired' ELSE 'active' END"""
_REFUSALS = {
    "not_authorized": (403, "Only the owner of an active agency can do this"),
    "bad_request": (400, "A valid email is required"),
    "already_open": (409, "An open invitation for this address already exists; revoke it first"),
    "not_open": (404, "No open invitation with this id"),
    "not_found": (404, "Affiliation not found"),
    "not_reviewable": (409, "Only an affiliation waiting for review can be decided"),
}


class InvitationIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    email: StrictStr = Field(min_length=5, max_length=254, pattern=EMAIL)


class AffiliationDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: str = Field(pattern="^(clear|refuse)$")
    note: StrictStr = Field(min_length=1, max_length=500)


def _uuid(value: str, missing: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise AuthError(404, missing, "not_found") from None


def _refuse(result: str) -> AuthError:
    status, message = _REFUSALS[result]
    return AuthError(status, message, result)


def _iso(row: dict) -> dict:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in row.items()}


@invitations_router.post("", status_code=201)
async def create_invitation(body: InvitationIn, request: Request,
                            principal: AgencyPrincipal = Depends(require_agency)) -> dict:
    """An invitation for one creator, bound to their email. The link is returned once and never stored."""
    svc = agency_auth(request)
    if not await svc.limiter.hit_rate_limit(f"agency:{principal.agency_id}", *CREATE_LIMIT):
        raise AuthError(429, "Too many invitations today. Please try again tomorrow.", "rate_limited")
    token = new_hex_token(32)
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT * FROM public.agency_invitation_create(%s, %s, %s, %s)",
                          (principal.account_id, body.email.lower(), sha256_hex(token), INVITATION_TTL_DAYS))
        row = await cur.fetchone()
    if row["o_result"] != "created":
        raise _refuse(row["o_result"])
    security_event("agency_invitation_created", level=20, agency_id=principal.agency_id,
                   invitation_id=str(row["o_invitation_id"]), client_ip=client_ip(request))
    return {"id": str(row["o_invitation_id"]), "expires_at": row["o_expires_at"].isoformat(),
            "url": f"{request.app.state.settings.public_link_url}/apply?agency_invite={token}"}


@invitations_router.get("")
async def list_invitations(request: Request, limit: int = Query(50, ge=1, le=200),
                           offset: int = Query(0, ge=0, le=100_000),
                           principal: AgencyPrincipal = Depends(require_agency)) -> dict:
    """This agency's invitations, newest first: the address it entered, the dates and a status only."""
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"""
            SELECT i.id::text, i.email, i.created_at, i.expires_at, {_STATUS} AS status
            FROM public.agency_invitations i LEFT JOIN public.agency_affiliations f ON f.invitation_id = i.id
            WHERE i.agency_id = %s ORDER BY i.created_at DESC, i.id LIMIT %s OFFSET %s
        """, (principal.agency_id, limit, offset))
        return {"invitations": [_iso(r) for r in await cur.fetchall()]}


@invitations_router.post("/{invitation_id}/revoke")
async def revoke_invitation(invitation_id: str, request: Request,
                            principal: AgencyPrincipal = Depends(require_agency)) -> dict:
    invitation_id = _uuid(invitation_id, "No open invitation with this id")
    async with request.app.state.db.connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT public.agency_invitation_revoke(%s, %s)", (principal.account_id, invitation_id))
        result = (await cur.fetchone())[0]
    if result != "revoked":
        raise _refuse(result)
    return {"id": invitation_id, "status": "revoked"}


# ── admin: affiliations ─────────────────────────────────────────────────────────────────────────────────────────

_AFFILIATION_SQL = """
    SELECT f.id::text, f.agency_id::text, g.name AS agency_name, f.signup_id::text, s.name AS applicant_name,
           s.email AS applicant_email, f.state, f.match_result, f.agreement_version, f.agreement_sha256,
           f.accepted_at, f.created_at, f.decided_by::text, f.decided_at, f.activated_at, f.activated_by::text
    FROM public.agency_affiliations f JOIN public.agencies g ON g.id = f.agency_id
    JOIN public.user_signups s ON s.id = f.signup_id
"""


@affiliations_router.get("")
async def list_affiliations(request: Request, state: str = "needs_admin_review",
                            limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=100_000),
                            current: CurrentUser = Depends(require_admin)) -> dict:
    """Affiliation records, newest first; state: needs_admin_review (default), pending_identity, active, refused,
    terminated or all."""
    if state not in ("needs_admin_review", "pending_identity", "active", "refused", "terminated", "all"):
        raise AuthError(400, "state must be one of: all, needs_admin_review, pending_identity, active, refused, "
                             "terminated", "bad_state")
    cond, params = ("true", ()) if state == "all" else ("f.state = %s", (state,))
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"{_AFFILIATION_SQL} WHERE {cond} ORDER BY f.created_at DESC, f.id LIMIT %s OFFSET %s",
                          (*params, limit, offset))
        return {"affiliations": [_iso(r) for r in await cur.fetchall()]}


@affiliations_router.get("/margin-warnings")
async def margin_warnings(request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    """OD-P8-3 renegotiation warnings (admin only): the creator's fee now below the rate in force, or the margin now
    below zero (or below the owner-approved minimum) at current costs. The alert itself is the 0088 monitor's."""
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT agency_id::text, affiliation_id::text, warning, rate_bp, fee_bp, cost_bp, margin_bp "
                          "FROM public.agency_commission_margin_warnings()")
        return {"warnings": await cur.fetchall()}


@affiliations_router.get("/{affiliation_id}")
async def get_affiliation(affiliation_id: str, request: Request,
                          current: CurrentUser = Depends(require_admin)) -> dict:
    affiliation_id = _uuid(affiliation_id, "Affiliation not found")
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"{_AFFILIATION_SQL} WHERE f.id = %s", (affiliation_id,))
        row = await cur.fetchone()
        if row is None:
            raise AuthError(404, "Affiliation not found", "not_found")
        await cur.execute("SELECT action, actor_user_id::text, note, created_at FROM public.agency_affiliation_events "
                          "WHERE affiliation_id = %s ORDER BY created_at, id", (affiliation_id,))
        return {"affiliation": _iso(row), "events": [_iso(e) for e in await cur.fetchall()]}


@affiliations_router.post("/{affiliation_id}/resolve")
async def resolve_affiliation(affiliation_id: str, body: AffiliationDecision, request: Request,
                              current: CurrentUser = Depends(require_admin),
                              stepup: StepUp = Depends(step_up("agency.affiliation.clear"))) -> dict:
    """An ambiguous match: clear (step-up agency.affiliation.clear; it then waits for the KYC identity check) or
    refuse (the agency sees the invitation closed, without a reason)."""
    affiliation_id = _uuid(affiliation_id, "Affiliation not found")
    grant = stepup.bind(f"agency-affiliation:{uid(affiliation_id)}", {}) if body.decision == "clear" else None

    class _Refused(Exception):
        pass
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await consume(cur, grant)
            await cur.execute("SELECT public.agency_affiliation_resolve(%s, %s, %s, %s)",
                              (affiliation_id, current.user.id, body.decision, body.note))
            result = (await cur.fetchone())[0]
            if result not in ("cleared", "refused"):
                raise _Refused(result)
    except _Refused as refused:
        if str(refused) == "not_authorized":  # _REFUSALS' sentence is the agency's
            raise AuthError(403, "Only an administrator who is signed in can decide this", "not_authorized") from None
        raise _refuse(str(refused)) from None
    security_event("agency_affiliation_resolved", level=20, user_id=current.user.id, reason=result,
                   affiliation_id=affiliation_id,
                   client_ip=client_ip(request))
    return await get_affiliation(affiliation_id, request, current)


# ── admin: the negotiated commission rate of an affiliation (fail-closed; nothing accrues here) ──────────────────

_RATE_REFUSALS = {
    "not_authorized": (403, "Only an active administrator can set a commission rate"),
    "reason_required": (400, "reason is required (at most 500 characters)"),
    "bad_request": (400, "rate_bp must be 1-10000 and effective_from a time"),
    "not_found": (404, "Affiliation not found"),
    "not_eligible": (409, "This affiliation cannot carry a commission rate"),
    "not_prospective": (409, "effective_from must be in the future (within 366 days) and after the latest rate"),
    "no_ceiling": (409, "No commission ceiling is configured yet (owner decision OD-P8): every rate is refused"),
    "above_ceiling": (409, "The rate is above the configured commission ceiling"),
    "platform_share_unknown": (409, "The creator's platform fee is not available yet (L-FEE-1): every rate is refused"),
    "zero_fee_creator": (409, "The creator's platform fee is 0 %: no commission can come from it"),
    "above_platform_fee": (409, "The rate is above the creator's platform fee"),
    # 0081 (OD-P8-2): the margin is calculated from the owner's validated cost inputs, never assumed
    "no_cost_inputs": (409, "No validated cost inputs are recorded yet: every rate is refused"),
    "cost_inputs_incomplete": (409, "A payment provider and currency in use has incomplete cost inputs: every rate is "
                                    "refused until the owner records them"),
    "loss_not_approved": (409, "This rate is below break-even and the owner has not approved this loss (or the "
                               "approval is used, withdrawn or does not cover it)"),
}


class CommissionRateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rate_bp: StrictInt = Field(ge=1, le=10000)
    effective_from: datetime
    reason: StrictStr = Field(min_length=1, max_length=500)


@affiliations_router.get("/{affiliation_id}/commission-rates")
async def list_commission_rates(affiliation_id: str, request: Request,
                                current: CurrentUser = Depends(require_admin)) -> dict:
    """The affiliation's rate history (immutable, newest first), the configured ceiling and the platform share."""
    affiliation_id = _uuid(affiliation_id, "Affiliation not found")
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT 1 FROM public.agency_affiliations WHERE id = %s", (affiliation_id,))
        if await cur.fetchone() is None:
            raise AuthError(404, "Affiliation not found", "not_found")
        # 0081: each rate's estimated margin, calculated at the time it was set (no hardcoded break-even)
        await cur.execute("SELECT r.id::text, r.rate_bp, r.previous_rate_bp, r.effective_from, r.set_by::text, "
                          "r.reason, r.created_at, m.fee_bp, m.cost_bp, m.break_even_bp, m.margin_bp, "
                          "m.loss_approval_id::text FROM public.agency_commission_rates r "
                          "LEFT JOIN public.agency_commission_rate_margins m ON m.rate_id = r.id "
                          "WHERE r.affiliation_id = %s ORDER BY r.effective_from DESC", (affiliation_id,))
        rates = [_iso(r) for r in await cur.fetchall()]
        await cur.execute("SELECT ceiling_bp FROM public.agency_commission_policy")
        ceiling = (await cur.fetchone())["ceiling_bp"]
    return {"rates": rates, "ceiling_bp": ceiling}


@affiliations_router.post("/{affiliation_id}/commission-rates", status_code=201)
async def set_commission_rate(affiliation_id: str, body: CommissionRateIn, request: Request,
                              current: CurrentUser = Depends(require_admin),
                              stepup: StepUp = Depends(step_up("agency.commission.set"))) -> dict:
    """Set the negotiated rate from a future time (prospective only; never edits an earlier rate). Step-up
    agency.commission.set on agency-affiliation:{id} with {rate_bp, effective_from} (epoch seconds). Refused while no
    ceiling is configured (OD-P8), while the creator's platform fee is unknown (L-FEE-1), on a 0 % creator and above
    the creator's platform fee (L-AGENCY-1)."""
    affiliation_id = _uuid(affiliation_id, "Affiliation not found")
    if body.effective_from.tzinfo is None:
        raise AuthError(400, "effective_from needs a time zone", "bad_request")
    epoch = int(body.effective_from.timestamp())
    grant = stepup.bind(f"agency-affiliation:{uid(affiliation_id)}", {"rate_bp": body.rate_bp, "effective_from": epoch})

    class _Refused(Exception):
        pass
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), \
                conn.cursor(row_factory=dict_row) as cur:
            await consume(cur, grant)
            await cur.execute("SELECT o_result, o_rate_id::text FROM public.agency_commission_rate_set(%s, %s, %s, %s, %s)",
                              (affiliation_id, current.user.id, body.rate_bp, epoch, body.reason))
            row = await cur.fetchone()
            if row["o_result"] != "set":
                raise _Refused(row["o_result"])
    except _Refused as refused:
        status, message = _RATE_REFUSALS[str(refused)]
        raise AuthError(status, message, str(refused)) from None
    security_event("agency_commission_rate_set", level=20, user_id=current.user.id, affiliation_id=affiliation_id,
                   rate_id=row["o_rate_id"], client_ip=client_ip(request))
    return await list_commission_rates(affiliation_id, request, current)


# ── admin: ending a partnership (invoice effects are owner decision OD-P5; nothing about money here) ──────────────

_TERMINATE_REFUSALS = {
    "not_authorized": (403, "Only an active administrator can end a partnership"),
    "bad_request": (400, "cause must be creator_request, agency_request, admin_decision or for_cause "
                         "(note at most 500)"),
    "not_found": (404, "Affiliation not found"),
    "not_terminable": (409, "Only an affiliation in review, awaiting its identity check or active can be ended"),
}


class TerminationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cause: Literal["creator_request", "agency_request", "admin_decision", "for_cause"]
    note: StrictStr | None = Field(None, max_length=500)


@affiliations_router.post("/{affiliation_id}/terminate")
async def terminate_affiliation(affiliation_id: str, body: TerminationIn, request: Request,
                                current: CurrentUser = Depends(require_admin),
                                stepup: StepUp = Depends(step_up("agency.affiliation.terminate"))) -> dict:
    """End a partnership now (step-up agency.affiliation.terminate on agency-affiliation:{id} with {cause}): final,
    history kept; no commission rate is in force from this moment and none can be set afterwards. for_cause (fraud,
    breach) is recorded as such. The agency sees the invitation as terminated. Invoice effects: OD-P5, none here."""
    affiliation_id = _uuid(affiliation_id, "Affiliation not found")
    grant = stepup.bind(f"agency-affiliation:{uid(affiliation_id)}", {"cause": body.cause})

    class _Refused(Exception):
        pass
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await consume(cur, grant)
            await cur.execute("SELECT public.agency_affiliation_terminate(%s, %s, %s, %s)",
                              (affiliation_id, current.user.id, body.cause, body.note))
            result = (await cur.fetchone())[0]
            if result != "terminated":
                raise _Refused(result)
    except _Refused as refused:
        status, message = _TERMINATE_REFUSALS[str(refused)]
        raise AuthError(status, message, str(refused)) from None
    security_event("agency_affiliation_terminated", level=20, user_id=current.user.id, affiliation_id=affiliation_id,
                   reason=body.cause, client_ip=client_ip(request))
    return await get_affiliation(affiliation_id, request, current)


_ACTIVATE_REFUSALS = {
    "not_authorized": (403, "Only an active administrator can activate a partnership"),
    "not_found": (404, "Affiliation not found"),
    "invalid_state": (409, "Only an affiliation awaiting its identity check can be activated"),
    "agency_inactive": (409, "A suspended or closed agency takes no new partnership"),
    "creator_not_onboarded": (409, "The creator's application is not approved or the creator is not active yet"),
    "kyc_not_approved": (409, "The creator's identity verification is not approved"),
    "kyc_payout_hold": (409, "The creator has an open KYC payout hold"),
    "identity_check_unavailable": (409, "The identity check against existing creators is not available yet (G7)"),
    "identity_ambiguous": (409, "The identity check is ambiguous: the partnership stays pending"),
    "identity_match": (409, "The creator's identity matches an existing creator: held for the owner's review"),
}
_SIGNED_OUT = "the administrator is no longer signed in"  # migration 9027's error, once cases may have been written
# 0082: these refusals COMMIT, so the identity cases opened on the way stay for the owner's review; they are told to
# the administrator only (no agency route reads an activation result)
_IDENTITY_REFUSALS = ("identity_check_unavailable", "identity_ambiguous", "identity_match")


@affiliations_router.post("/{affiliation_id}/activate")
async def activate_affiliation(affiliation_id: str, request: Request, current: CurrentUser = Depends(require_admin),
                               stepup: StepUp = Depends(step_up("agency.affiliation.activate"))) -> dict:
    """G7: make a partnership effective (step-up agency.affiliation.activate on agency-affiliation:{id} with
    {action: activate}). The database checks the agency, the creator's approval and KYC, and the identity check against
    existing creators (0082; 'unavailable' while it is disabled). No commission before activated_at is ever eligible."""
    affiliation_id = _uuid(affiliation_id, "Affiliation not found")
    grant = stepup.bind(f"agency-affiliation:{uid(affiliation_id)}", {"action": "activate"})

    class _Refused(Exception):
        pass
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await consume(cur, grant)
            await cur.execute("SELECT o_result FROM public.agency_affiliation_activate(%s, %s)",
                              (affiliation_id, current.user.id))
            result = (await cur.fetchone())[0]
            if result != "activated" and result not in _IDENTITY_REFUSALS:
                raise _Refused(result)  # rolls back: nothing was written
    except psycopg.errors.InsufficientPrivilege as exc:
        if _SIGNED_OUT not in str(exc):
            raise
        raise AuthError(*_ACTIVATE_REFUSALS["not_authorized"], "not_authorized", "not_authorized") from None
    except _Refused as refused:
        status, message = _ACTIVATE_REFUSALS[str(refused)]
        raise AuthError(status, message, str(refused), str(refused)) from None
    if result in _IDENTITY_REFUSALS:  # committed above: only the opened cases were written
        security_event("agency_affiliation_identity_refused", level=20, user_id=current.user.id,
                       affiliation_id=affiliation_id, reason=result, client_ip=client_ip(request))
        status, message = _ACTIVATE_REFUSALS[result]
        raise AuthError(status, message, result, result)
    security_event("agency_affiliation_activated", level=20, user_id=current.user.id, affiliation_id=affiliation_id,
                   client_ip=client_ip(request))
    return await get_affiliation(affiliation_id, request, current)
