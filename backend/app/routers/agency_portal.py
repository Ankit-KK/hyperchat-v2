"""The agency portal API (/api/v1/agency/*, Partner Program G02) and the admin agency routes (/api/v1/admin/agencies).

Isolation rules are in app.agency.auth. Nothing here accepts an x-api-key, a main session or an admin session as an
agency principal; agency routes answer only for an agency session presented from the agency tier.
"""

import re
import uuid
from typing import Literal

import psycopg
from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, Response
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from app.agency.auth import (
    AgencyPrincipal,
    agency_auth,
    clear_agency_cookie,
    public_principal,
    require_agency,
    require_agency_origin,
    set_agency_cookie,
)
from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.email import render
from app.auth.service import AuthError
from app.auth.tokens import new_hex_token, sha256_hex
from app.security.audit import security_event
from app.stepup.actions import StepUp, step_up, uid
from app.stepup.canonical import CanonicalError, canonical_json
from app.stepup.grants import Grant, StepUpRefused, StepUpRequired, consume

portal_router = APIRouter(prefix="/api/v1/agency", tags=["agency"])
admin_agencies_router = APIRouter(prefix="/api/v1/admin/agencies", tags=["agency"])
OWNER_INVITE_TTL_DAYS = 7
_ISSUE_REFUSALS = {
    "not_found": (404, "Agency not found"),
    "not_authorized": (403, "Only an active administrator can invite"),
    "agency_not_active": (409, "Only an active agency can be given an owner"),
    "owner_exists": (409, "This agency already has an owner account"),
    "account_exists": (409, "An agency account already uses this address"),
    "bad_ttl": (400, "Invalid invitation lifetime"),
}


class AgencyLoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: StrictStr = Field(max_length=254)
    password: StrictStr = Field(max_length=1024)


class AgencyAcceptIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: StrictStr = Field(max_length=256)
    password: StrictStr = Field(max_length=1024)


class AgencyForgotIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: StrictStr = Field(max_length=254)


class AgencyResetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: StrictStr = Field(max_length=256)
    new_password: StrictStr = Field(max_length=1024)


def _signed_in(response: Response, request: Request, token: str, csrf: str) -> dict:
    set_agency_cookie(response, agency_auth(request), token)
    return {"csrf_token": csrf}


@portal_router.post("/auth/login")
async def agency_login(body: AgencyLoginIn, request: Request, response: Response) -> dict:
    svc = agency_auth(request)
    require_agency_origin(request, required=True)  # login CSRF
    token, csrf = await svc.login(body.email, body.password, client_ip(request), request.headers.get("user-agent"))
    return _signed_in(response, request, token, csrf)


@portal_router.post("/auth/invites/accept")
async def agency_accept_invite(body: AgencyAcceptIn, request: Request, response: Response) -> dict:
    """Accept the owner invitation: creates the agency owner account (a new, separate identity) and signs it in."""
    svc = agency_auth(request)
    require_agency_origin(request, required=True)
    token, csrf = await svc.accept_invite(body.token, body.password, client_ip(request),
                                          request.headers.get("user-agent"))
    return _signed_in(response, request, token, csrf)


@portal_router.post("/auth/password/forgot", status_code=202)
async def agency_forgot_password(body: AgencyForgotIn, request: Request, background: BackgroundTasks) -> dict:
    """Request an agency owner reset link (migration 0079). The same answer whether or not the address has an agency
    account; the lookup and the email run after the response. Never touches a HyperChat (creator) account."""
    svc = agency_auth(request)
    require_agency_origin(request, required=True)
    await svc.request_reset(body.email, client_ip(request), background.add_task, request.app.state.auth.sender)
    return {"message": "If an agency account exists for this email, a reset link has been sent."}


@portal_router.post("/auth/password/reset")
async def agency_reset_password(body: AgencyResetIn, request: Request) -> dict:
    """Spend a reset link once: sets the new password and signs every agency session of the account out."""
    svc = agency_auth(request)
    require_agency_origin(request, required=True)
    await svc.reset_password(body.token, body.new_password, client_ip(request))
    return {"message": "Password has been reset. You can now sign in to the partner portal with your new password."}


@portal_router.get("/auth/session")
async def agency_session(request: Request, principal: AgencyPrincipal = Depends(require_agency)) -> dict:
    """Who is signed in to the agency portal, and the CSRF token to send with every write."""
    return {**public_principal(principal), "csrf_token": agency_auth(request).csrf_token(principal.session_id)}


@portal_router.post("/auth/logout")
async def agency_logout(request: Request, response: Response,
                        principal: AgencyPrincipal = Depends(require_agency)) -> dict:
    svc = agency_auth(request)
    await svc.repo.revoke(principal.session_id)
    clear_agency_cookie(response, svc)
    return {"success": True}


@portal_router.get("/me")
async def agency_me(principal: AgencyPrincipal = Depends(require_agency)) -> dict:
    """The signed-in owner's account and agency (its own records only)."""
    return public_principal(principal)


# What an agency may see of its affiliations (CR-07..CR-11, CR-20): one coarse status. Review and identity-check stages
# collapse into "pending" (telling them apart would reveal an ambiguous match about another person), a refusal is
# "closed" with no reason. No creator name, KYC, donation or money figure is ever part of an agency aggregate.
AFFILIATION_VIEW = {"needs_admin_review": "pending", "pending_identity": "pending", "refused": "closed",
                    "active": "active"}  # 0064's state CHECK forbids "active" until the KYC check (G7) adds it
INVITATION_STATES = ("active", "redeemed", "closed", "expired", "revoked")
_INVITATION_STATUS = """CASE WHEN i.revoked_at IS NOT NULL THEN 'revoked'
                             WHEN i.redeemed_at IS NOT NULL AND f.state = 'refused' THEN 'closed'
                             WHEN i.redeemed_at IS NOT NULL THEN 'redeemed'
                             WHEN i.expires_at <= now() THEN 'expired' ELSE 'active' END"""


@portal_router.get("/dashboard")
async def agency_dashboard(request: Request, principal: AgencyPrincipal = Depends(require_agency)) -> dict:
    """The agency's own aggregates: its invitations and affiliations by coarse status. Counts only, filtered by the
    session's agency in SQL; never another agency's records, a creator's identity or any money figure (commission is
    not accrued yet)."""
    async with request.app.state.db.connection() as conn, conn.cursor() as cur:
        await cur.execute(f"""
            SELECT {_INVITATION_STATUS} AS status, count(*) FROM public.agency_invitations i
            LEFT JOIN public.agency_affiliations f ON f.invitation_id = i.id
            WHERE i.agency_id = %s GROUP BY 1
        """, (principal.agency_id,))
        invitations = dict.fromkeys(INVITATION_STATES, 0) | dict(await cur.fetchall())
        await cur.execute("SELECT state, count(*) FROM public.agency_affiliations WHERE agency_id = %s GROUP BY 1",
                          (principal.agency_id,))
        affiliations = {"pending": 0, "active": 0, "closed": 0}
        for state, n in await cur.fetchall():
            affiliations[AFFILIATION_VIEW.get(state, "closed")] += n  # a later state (e.g. terminated): closed
        payouts = await payout_availability(cur, principal.agency_id)
    return {"agency": public_principal(principal)["agency"],
            "invitations": {**invitations, "total": sum(invitations.values())},
            "affiliations": {**affiliations, "total": sum(affiliations.values())},
            "payouts": payouts}


async def payout_availability(cur, agency_id: str) -> dict:
    """0103: whether agency payouts are enabled in the agency's country ("payments not yet available in your country"
    otherwise) and in which currencies. Never the evidence or the required verification fields."""
    await cur.execute("SELECT o_available, o_reason, o_currencies FROM public.agency_payout_availability(%s)",
                      (agency_id,))
    available, reason, currencies = await cur.fetchone()
    return {"available": available, "reason": reason, "currencies": list(currencies)}


# ── admin: agencies and their owner invitation ───────────────────────────────────────────────────────────────────

def _agency_id(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise AuthError(404, "Agency not found", "not_found") from None


def _iso(row: dict) -> dict:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in row.items()}


_AGENCY_SQL = """
    SELECT g.id::text, g.name, g.country_code, g.status, g.classification, g.created_at, a.id::text AS application_id,
           a.contact_email, acct.id::text AS owner_account_id, acct.last_login_at AS owner_last_login_at,
           (SELECT CASE WHEN i.accepted_at IS NOT NULL THEN 'accepted' WHEN i.revoked_at IS NOT NULL THEN 'revoked'
                        WHEN i.expires_at <= now() THEN 'expired' ELSE 'pending' END
            FROM public.agency_owner_invites i WHERE i.agency_id = g.id ORDER BY i.created_at DESC, i.id LIMIT 1)
           AS owner_invite,
           EXISTS (SELECT 1 FROM public.agency_for_cause_holds h WHERE h.agency_id = g.id
                   AND h.affiliation_id IS NULL AND NOT EXISTS
                   (SELECT 1 FROM public.agency_for_cause_decisions d WHERE d.hold_id = h.id)) AS for_cause_hold_open
    FROM public.agencies g
    JOIN public.agency_applications a ON a.agency_id = g.id
    LEFT JOIN public.agency_accounts acct ON acct.agency_id = g.id
"""


async def _agencies(request: Request, where: str, params: tuple, limit: int = 200, offset: int = 0) -> list[dict]:
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"{_AGENCY_SQL} WHERE {where} ORDER BY g.created_at DESC, g.id LIMIT %s OFFSET %s",
                          (*params, limit, offset))
        return [_iso(r) for r in await cur.fetchall()]


@admin_agencies_router.get("")
async def list_agencies(request: Request, limit: int = Query(50, ge=1, le=200),
                        offset: int = Query(0, ge=0, le=100_000),
                        current: CurrentUser = Depends(require_admin)) -> dict:
    """Agencies, newest first, with their owner account and latest owner invitation state."""
    return {"agencies": await _agencies(request, "true", (), limit, offset)}


@admin_agencies_router.get("/{agency_id}")
async def get_agency(agency_id: str, request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    rows = await _agencies(request, "g.id = %s", (_agency_id(agency_id),))
    if not rows:
        raise AuthError(404, "Agency not found", "not_found")
    async with request.app.state.db.connection() as conn, conn.cursor() as cur:
        payouts = await payout_availability(cur, rows[0]["id"])
    return {"agency": rows[0], "payouts": payouts}


async def _issue(request: Request, agency_id: str, actor_id: str, token_hash: str, grant: Grant | None) -> dict:
    class _Refused(Exception):
        pass
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), \
                conn.cursor(row_factory=dict_row) as cur:
            await consume(cur, grant)
            await cur.execute("SELECT * FROM public.agency_owner_invite_issue(%s, %s, %s, %s)",
                              (agency_id, actor_id, token_hash, OWNER_INVITE_TTL_DAYS))
            row = await cur.fetchone()
            if row["o_result"] != "issued":
                raise _Refused(row["o_result"])  # rolls back: the grant stays unspent
            return row
    except _Refused as refused:
        status, message = _ISSUE_REFUSALS[str(refused)]
        raise AuthError(status, message, str(refused)) from None


async def _withdraw(request: Request, invite_id: str, actor_id: str) -> None:
    """A link whose delivery is unknown is revoked (as app.auth.service does for account invitations)."""
    try:
        async with request.app.state.db.connection() as conn, conn.cursor() as cur:
            await cur.execute("SELECT public.agency_owner_invite_withdraw(%s, %s)", (invite_id, actor_id))
            if not (await cur.fetchone())[0]:  # the link stays open until it expires, is replaced or is used
                security_event("agency_owner_invite_withdraw_failed", level=40, reason="refused", invite_id=invite_id)
    except psycopg.Error as exc:
        security_event("agency_owner_invite_withdraw_failed", level=40, reason=type(exc).__name__,
                       invite_id=invite_id)


def margin_summary(rows: list[dict]) -> dict:
    """The one definition of an agency's margin and loss (0081, OD-P8-2): a margin per partnership; the agency's net is
    their sum, its loss the sum of the negative ones only. Per currency, never mixed, plus an INR total from the
    recorded INR amounts. Cost is estimated until settlement data exists; donations on a pair without complete costs
    are counted as cost unknown and left out of the margin."""
    per_currency: dict[str, dict] = {}
    inr_by_partnership: dict[str, int] = {}
    for r in rows:
        c = per_currency.setdefault(r["currency"], {"net_margin_minor": 0, "loss_minor": 0, "cost_unknown": 0})
        c["net_margin_minor"] += r["margin_minor"]
        c["loss_minor"] += min(r["margin_minor"], 0)
        c["cost_unknown"] += r["cost_unknown"]
        inr_by_partnership[r["affiliation_id"]] = inr_by_partnership.get(r["affiliation_id"], 0) + r["margin_inr_paise"]
    return {"by_currency": per_currency, "inr_total": {
        "net_margin_paise": sum(inr_by_partnership.values()),
        "loss_paise": sum(v for v in inr_by_partnership.values() if v < 0)}, "cost_estimated": True}


@admin_agencies_router.get("/{agency_id}/margins")
async def agency_margins(agency_id: str, request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    """Estimated and actual commission margins of one agency (0081, admin only; nothing of this reaches the agency
    portal or a creator): per partnership and currency, the summary, and the agency's renegotiation warnings. The cost
    is estimated on the gross as recognized, before refunds (a provider may keep its fee); platform and commission are
    net of refunds."""
    agency_id = _agency_id(agency_id)
    if not await _agencies(request, "g.id = %s", (agency_id,)):
        raise AuthError(404, "Agency not found", "not_found")
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT affiliation_id::text, currency, donations, cost_unknown, gross_minor, platform_minor, "
                          "commission_minor, commission_held_minor, cost_minor, margin_minor, gross_inr_paise, "
                          "platform_inr_paise, commission_inr_paise, commission_held_inr_paise, cost_inr_paise, "
                          "margin_inr_paise FROM public.agency_commission_margins(%s)", (agency_id,))
        rows = await cur.fetchall()
        await cur.execute("SELECT affiliation_id::text, warning, rate_bp, fee_bp, cost_bp, margin_bp "
                          "FROM public.agency_commission_margin_warnings() WHERE agency_id = %s", (agency_id,))
        warnings = await cur.fetchall()
    return {"partnerships": rows, "summary": margin_summary(rows), "warnings": warnings}


@admin_agencies_router.post("/{agency_id}/owner-invite", status_code=201)
async def invite_agency_owner(agency_id: str, request: Request, current: CurrentUser = Depends(require_admin),
                              stepup: StepUp = Depends(step_up("agency.owner.invite"))) -> dict:
    """Send (or resend: the previous open link is revoked) the agency owner's invitation to the approved
    application's contact address. Accepting it creates the agency owner account (agency portal only)."""
    svc = agency_auth(request)
    agency_id = _agency_id(agency_id)
    rows = await _agencies(request, "g.id = %s", (agency_id,))
    if not rows:
        raise AuthError(404, "Agency not found", "not_found")
    grant = stepup.bind(f"agency:{uid(agency_id)}", {"email": rows[0]["contact_email"]})
    token = new_hex_token(32)
    row = await _issue(request, agency_id, current.user.id, sha256_hex(token), grant)
    url = f"{svc.settings.agency_link_url}/accept-invite?token={token}"
    try:
        await request.app.state.auth.sender.send(render("agency-owner-invite", row["o_email"], url))
    except Exception as exc:  # noqa: BLE001 - the class only, never the address or link
        security_event("agency_owner_invite_delivery_unconfirmed", reason=type(exc).__name__, user_id=current.user.id,
                       invite_id=str(row["o_invite_id"]))
        await _withdraw(request, str(row["o_invite_id"]), current.user.id)
        raise AuthError(502, "Invitation delivery could not be confirmed. Please retry.",
                        "invite_delivery_unconfirmed") from None
    security_event("agency_owner_invite_created", level=20, user_id=current.user.id, agency_id=agency_id)
    result = {"invite_id": str(row["o_invite_id"]), "expires_at": row["o_expires_at"].isoformat(),
              "replaced": row["o_replaced"]}
    if svc.settings.auth_return_invite_links:
        result["accept_url"] = url
    return result


class AgencyCloseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cause: Literal["agency_request", "admin_decision", "for_cause"]
    note: StrictStr = Field(min_length=1, max_length=500)


_CLOSE_REFUSALS = {
    "not_authorized": (403, "Only an active administrator can close an agency"),
    "bad_request": (400, "cause must be agency_request, admin_decision or for_cause"),
    "reason_required": (400, "note is required (at most 500 characters)"),
    "not_found": (404, "Agency not found"),
    "already_closed": (409, "This agency is already closed"),
}


class AgencySuspendIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cause: Literal["agency_request", "admin_decision", "for_cause"]
    note: StrictStr = Field(min_length=1, max_length=500)


class AgencyReinstateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: StrictStr = Field(min_length=1, max_length=500)


_STATUS_REFUSALS = {
    "not_authorized": (403, "Only an active administrator can change an agency's status"),
    "bad_request": (400, "cause must be agency_request, admin_decision or for_cause"),
    "reason_required": (400, "note is required (at most 500 characters)"),
    "not_found": (404, "Agency not found"),
    "not_active": (409, "Only an active agency can be suspended"),
    "not_suspended": (409, "Only a suspended agency can be reinstated"),
    "for_cause_hold": (409, "A for-cause hold is open: only the owner's recorded decision can lift it"),
}


async def _status_change(request: Request, grant, sql: str, params: tuple, done: str,
                         refusals: dict = _STATUS_REFUSALS) -> None:
    class _Refused(Exception):
        pass
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await consume(cur, grant)
            await cur.execute(sql, params)
            result = (await cur.fetchone())[0]
            if result != done:
                raise _Refused(result)
    except _Refused as refused:
        status, message = refusals[str(refused)]
        raise AuthError(status, message, str(refused)) from None


@admin_agencies_router.post("/{agency_id}/suspend")
async def suspend_agency(agency_id: str, body: AgencySuspendIn, request: Request,
                         current: CurrentUser = Depends(require_admin),
                         stepup: StepUp = Depends(step_up("agency.suspend"))) -> dict:
    """Suspend an active agency (OD-P4; step-up agency.suspend on agency:{id} with {cause}). Its commission keeps being
    recorded, on hold; it cannot submit invoices and none is approved. Cause for_cause also opens a for-cause hold
    (OD-P5) that only the owner's recorded decision closes."""
    agency_id = _agency_id(agency_id)
    grant = stepup.bind(f"agency:{uid(agency_id)}", {"cause": body.cause})
    await _status_change(request, grant, "SELECT public.agency_suspend(%s, %s, %s, %s)",
                         (agency_id, current.user.id, body.cause, body.note), "suspended")
    security_event("agency_suspended", level=20, user_id=current.user.id, agency_id=agency_id, reason=body.cause,
                   client_ip=client_ip(request))
    return {"agency": (await _agencies(request, "g.id = %s", (agency_id,)))[0]}


@admin_agencies_router.post("/{agency_id}/reinstate")
async def reinstate_agency(agency_id: str, body: AgencyReinstateIn, request: Request,
                           current: CurrentUser = Depends(require_admin),
                           stepup: StepUp = Depends(step_up("agency.reinstate"))) -> dict:
    """Reinstate a suspended agency (step-up agency.reinstate on agency:{id}); refused while a for-cause hold is open.
    Held commission is not released by this: the owner records the release (OD-P4)."""
    agency_id = _agency_id(agency_id)
    grant = stepup.bind(f"agency:{uid(agency_id)}", {})
    await _status_change(request, grant, "SELECT public.agency_reinstate(%s, %s, %s)",
                         (agency_id, current.user.id, body.note), "reinstated")
    security_event("agency_reinstated", level=20, user_id=current.user.id, agency_id=agency_id,
                   client_ip=client_ip(request))
    return {"agency": (await _agencies(request, "g.id = %s", (agency_id,)))[0]}


class AgencyClassifyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    classification: Literal["real", "test"]
    reason: StrictStr = Field(min_length=1, max_length=500)


_CLASSIFY_REFUSALS = {
    "not_authorized": (403, "Only an active administrator can classify an agency"),
    "bad_request": (400, "classification must be real or test"),
    "reason_required": (400, "reason is required (at most 500 characters)"),
    "not_found": (404, "Agency not found"),
    "unchanged": (409, "The agency already has this classification"),
    "step_up_required": (403, "Approve this action with your passkey"),
}


@admin_agencies_router.post("/{agency_id}/classification")
async def classify_agency(agency_id: str, body: AgencyClassifyIn, request: Request,
                          current: CurrentUser = Depends(require_admin),
                          stepup: StepUp = Depends(step_up("agency.classify"))) -> dict:
    """Mark an agency real or test, in any status (step-up agency.classify on agency:{id} with {classification}).
    Public statistics count only real agencies and their creators; commission, invoices, holds and payouts never read
    this. The history is kept with the reason."""
    agency_id = _agency_id(agency_id)
    target, params = f"agency:{uid(agency_id)}", {"classification": body.classification}
    grant = stepup.bind(target, params)
    if grant is None:  # a grant is required even while enforcement is draft (as 0082)
        raise StepUpRequired("agency.classify", target, params)
    await _status_change(request, grant, "SELECT public.agency_classify(%s, %s, %s, %s)",
                         (agency_id, current.user.id, body.classification, body.reason), "classified",
                         _CLASSIFY_REFUSALS)
    security_event("agency_classified", level=20, user_id=current.user.id, agency_id=agency_id,
                   reason=body.classification, client_ip=client_ip(request))
    return {"agency": (await _agencies(request, "g.id = %s", (agency_id,)))[0]}


@admin_agencies_router.post("/{agency_id}/close")
async def close_agency(agency_id: str, body: AgencyCloseIn, request: Request,
                       current: CurrentUser = Depends(require_admin),
                       stepup: StepUp = Depends(step_up("agency.close"))) -> dict:
    """End the partnership with an agency (step-up agency.close on agency:{id} with {cause}; final): it becomes
    closed, its open partnerships are terminated, its open invitations and owner invitations revoked and its portal
    sessions revoked, in one transaction (audited with the cause). Commission earned before stays (OD-P5); a closure
    not for cause leaves the owner a restricted portal (balance and invoice submission), a closure for cause locks the
    portal and opens a for-cause hold (0080)."""
    agency_id = _agency_id(agency_id)
    grant = stepup.bind(f"agency:{uid(agency_id)}", {"cause": body.cause})

    class _Refused(Exception):
        pass
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await consume(cur, grant)
            await cur.execute("SELECT public.agency_close(%s, %s, %s, %s)",
                              (agency_id, current.user.id, body.cause, body.note))
            result = (await cur.fetchone())[0]
            if result != "closed":
                raise _Refused(result)
    except _Refused as refused:
        status, message = _CLOSE_REFUSALS[str(refused)]
        raise AuthError(status, message, str(refused)) from None
    security_event("agency_closed", level=20, user_id=current.user.id, agency_id=agency_id, reason=body.cause,
                   client_ip=client_ip(request))
    rows = await _agencies(request, "g.id = %s", (agency_id,))
    return {"agency": rows[0]}


# ── admin: agency (payee) verification, G7 (migration 0104) ─────────────────────────────────────────────────────────

class VerificationIn(BaseModel):
    """Masked payment details only: never a full account number (an unknown field is refused)."""
    model_config = ConfigDict(extra="forbid")
    action: Literal["verify", "revoke"]
    fields: dict[str, StrictStr] = Field(default_factory=dict, max_length=10)
    evidence: dict = Field(min_length=1, max_length=20)
    reason: StrictStr | None = Field(default=None, max_length=500)


# 0104's payee fields; the database trims spaces from those not in _EXACT_FIELDS
PAYEE_FIELDS = ("legal_name", "organization_type", "registration_id", "tax_id_type", "tax_id", "registered_address",
                "payout_method", "account_last4", "bank_code", "beneficiary_ref")
# Free text in which a long number is refused, as a full account number typed by mistake (0133's own rule and texts). Not
# the tax and registration numbers, which may be long: the page warns about those.
_FREE_TEXT = ("legal_name", "organization_type", "registered_address", "beneficiary_ref")
LONG_NUMBER = re.compile("[0-9]{9}|[0-9]{3,6}([ -][0-9]{3,6}){2}")
SHA256 = re.compile("[0-9A-Fa-f]{64}")
_EXACT_FIELDS = {"tax_id_type", "payout_method", "account_last4", "bank_code"}


def verification_params(body: VerificationIn, country_code: str | None, current_id: str | None = None) -> dict:
    """What the passkey approves, as agency_verification_record reads it back from the row it stores (0133): every
    payee field, the country, the reason and the evidence's SHA-256. A revocation stores only the last two
    and also names the verification it ends (`current_id`: the agency's newest event)."""
    text = "\n".join([*(body.fields.get(k, "") for k in _FREE_TEXT), body.reason or "",
                      canonical_json(body.evidence, max_string=4096)])
    if LONG_NUMBER.search(SHA256.sub("", text)):
        raise CanonicalError("a long number")  # never the number itself
    stored = {"action": body.action, "reason": (body.reason or "").strip(" ") or None,
              "evidence_sha256": sha256_hex(canonical_json(body.evidence, max_string=4096))}
    if body.action == "revoke":
        canonical_json(stored)
        return {**stored, "verification_id": current_id}
    if set(body.fields) - set(PAYEE_FIELDS):
        raise CanonicalError("unknown field")
    fields = {k: v if v is None or k in _EXACT_FIELDS else v.strip(" ")
              for k, v in ((k, body.fields.get(k)) for k in PAYEE_FIELDS)}
    params = {**stored, "country_code": country_code, **fields}
    canonical_json(params)  # refused here, before anybody is asked to approve it
    return params


_VERIFICATION_REFUSALS = {
    "not_authorized": (403, "Only an active administrator can record a verification"),
    "bad_request": (400, "Check the fields (known names only, masked details) and the evidence. A long number, such as "
                         "a full account number, is refused"),
    "not_found": (404, "Agency not found"),
    "reason_required": (400, "A reason is required to revoke a verification"),
    "not_verified": (409, "The agency has no current verification to revoke"),
    "agency_inactive": (409, "A suspended or closed agency cannot be verified"),
    "country_not_enabled": (409, "Agency payouts are not enabled in this agency's country yet"),
    "country_misconfigured": (409, "This country's verification requirements are misconfigured"),
    "missing_required_field": (422, "A field this country requires is missing or not allowed"),
}
_VERIFICATION_COLUMNS = ("id::text, action, country_code, legal_name, organization_type, registration_id, tax_id_type, "
                         "tax_id, registered_address, payout_method, account_last4, bank_code, beneficiary_ref, reason, "
                         "verified_by::text, verified_at")


@admin_agencies_router.get("/{agency_id}/verification")
async def get_agency_verification(agency_id: str, request: Request,
                                  current: CurrentUser = Depends(require_admin)) -> dict:
    """The agency's verification events, newest first (masked payment details only), and whether one is current."""
    agency_id = _agency_id(agency_id)
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT country_code FROM public.agencies WHERE id = %s", (agency_id,))
        agency = await cur.fetchone()
        if agency is None:
            raise AuthError(404, "Agency not found", "not_found")
        await cur.execute(f"SELECT {_VERIFICATION_COLUMNS} FROM public.agency_payee_verifications WHERE agency_id = %s "
                          "ORDER BY verified_at DESC, id DESC", (agency_id,))
        events = [_iso(r) for r in await cur.fetchall()]
    async with request.app.state.db.connection() as conn, conn.cursor() as cur:
        payouts = await payout_availability(cur, agency_id)
    # as agency_verified (0104): the newest event, for the agency's current country
    verified = bool(events) and events[0]["action"] == "verified" and events[0]["country_code"] == agency["country_code"]
    return {"verified": verified, "events": events, "payouts": payouts}


@admin_agencies_router.post("/{agency_id}/verification", status_code=201)
async def record_agency_verification(agency_id: str, body: VerificationIn, request: Request,
                                     current: CurrentUser = Depends(require_admin),
                                     stepup: StepUp = Depends(step_up("agency.verification.record"))) -> dict:
    """verify | revoke (step-up agency.verification.record on agency:{id}, required even while enforcement is draft).
    A verification is approved for exactly its payee fields, country, reason and evidence (0133), a revocation for its
    reason, evidence and the verification it ends. The newest event decides: a revocation immediately blocks invoice approval and payment."""
    agency_id = _agency_id(agency_id)
    async with request.app.state.db.connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT g.country_code, (SELECT v.id::text FROM public.agency_payee_verifications v WHERE "
                          "v.agency_id = g.id ORDER BY v.verified_at DESC, v.id DESC LIMIT 1) "
                          "FROM public.agencies g WHERE g.id = %s", (agency_id,))
        agency = await cur.fetchone()
    if agency is None:
        raise AuthError(404, "Agency not found", "not_found", "not_found")
    target = f"agency:{uid(agency_id)}"
    if body.action == "revoke" and not (body.reason or "").strip(" "):  # before anybody is asked to approve it
        status, message = _VERIFICATION_REFUSALS["reason_required"]
        raise AuthError(status, message, "reason_required", "reason_required")
    try:
        params = verification_params(body, *agency)
    except CanonicalError:
        status, message = _VERIFICATION_REFUSALS["bad_request"]
        raise AuthError(status, message, "bad_request", "bad_request") from None
    grant = stepup.bind(target, params)

    class _Refused(Exception):
        pass
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await consume(cur, grant)
            await cur.execute("SELECT o_result FROM public.agency_verification_record("
                              "%s, %s, %s, %s, %s, %s)",
                              (agency_id, current.user.id, body.action, Jsonb(body.fields), Jsonb(body.evidence),
                               body.reason))
            (result,) = await cur.fetchone()
            if result == "step_up_required":  # draft without a grant, after every other refusal
                raise StepUpRequired("agency.verification.record", target, params)
            if result not in ("verified", "revoked"):
                raise _Refused(result)
    except _Refused as refused:
        status, message = _VERIFICATION_REFUSALS[str(refused)]
        raise AuthError(status, message, str(refused), str(refused)) from None
    except psycopg.errors.InsufficientPrivilege as exc:
        if "step-up" not in str(exc):
            raise
        raise StepUpRefused("mismatch") from None  # what would be stored was not approved (e.g. the country changed)
    if result == "revoked":  # a literal name: docs/backup-recovery.md searches the log for it
        security_event("agency_verification_revoked", level=20, user_id=current.user.id, agency_id=agency_id,
                       client_ip=client_ip(request))
    else:
        security_event("agency_verification_verified", level=20, user_id=current.user.id, agency_id=agency_id,
                       client_ip=client_ip(request))
    return await get_agency_verification(agency_id, request, current)


class CommissionReleaseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    donations: list[uuid.UUID] = Field(min_length=1, max_length=500)
    net_minor: StrictInt = Field(gt=0, le=2**53 - 1)
    currency: StrictStr = Field(pattern=r"^[A-Z]{3}$")
    digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    reason: StrictStr = Field(min_length=1, max_length=500)


_RELEASE_REFUSALS = {
    "bad_request": (400, "The release is not valid"),
    "not_found": (404, "Agency not found"),
    "not_authorized": (403, "Only an active administrator can release commission"),
    "changed": (409, "The held commission changed since this list was read. Reload it and check again."),
}


@admin_agencies_router.get("/{agency_id}/held-commission")
async def held_commission(agency_id: str, request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    """The agency's held commission per donation (0113, admin only), oldest first. `refusal` is null when an
    administrator may release the item, otherwise why not."""
    agency_id = _agency_id(agency_id)
    if not await _agencies(request, "g.id = %s", (agency_id,)):
        raise AuthError(404, "Agency not found", "not_found")
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT r.donation_id::text, r.affiliation_id::text, s.name AS creator_name, r.currency, "
                          "r.net_minor, r.posted_at, r.ended_at, r.refusal FROM public.agency_commission_releasable(%s) r "
                          "JOIN public.agency_affiliations f ON f.id = r.affiliation_id "
                          "JOIN public.user_signups s ON s.id = f.signup_id ORDER BY r.posted_at, r.donation_id",
                          (agency_id,))
        return {"held": [_iso(r) for r in await cur.fetchall()]}


@admin_agencies_router.post("/{agency_id}/held-commission/release")
async def release_commission(agency_id: str, body: CommissionReleaseIn, request: Request,
                             current: CurrentUser = Depends(require_admin),
                             stepup: StepUp = Depends(step_up("agency.commission.release"))) -> dict:
    """Release commission held only because the partnership ended normally (0113; step-up agency.commission.release on
    agency:{id} with {count, currency, digest, net_minor, reason}, always required). All or nothing. It only lifts the
    hold: nothing is invoiced or paid. `digest` is the SHA-256 of the lines "donation id:net amount", sorted by id and
    joined by newlines, so the passkey covers exactly the displayed list."""
    agency_id, reason = _agency_id(agency_id), body.reason.strip(" ")  # as the definer's btrim
    target = f"agency:{uid(agency_id)}"
    params = {"count": len(body.donations), "currency": body.currency, "digest": body.digest,
              "net_minor": body.net_minor, "reason": reason}
    grant = stepup.bind(target, params)
    if grant is None:  # never the draft legacy path for money
        raise StepUpRequired(stepup.action, target, params)

    class _Refused(Exception):
        pass
    try:
        async with request.app.state.db.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await consume(cur, grant)
            await cur.execute("SELECT o_result, o_release FROM public.agency_commission_release(%s, %s, %s, %s, %s, %s)",
                              (agency_id, body.donations, body.net_minor, body.currency, body.digest, reason))
            result, release = await cur.fetchone()
            # 'released' wrote the operator alert too (0113): the release and its notice commit together, or neither
            if result != "released":
                raise _Refused(result)  # rolls back: the grant stays unspent
    except _Refused as refused:
        status, message = _RELEASE_REFUSALS[str(refused)]
        raise AuthError(status, message, str(refused), code=str(refused)) from None
    except psycopg.errors.CheckViolation:  # 0080's own checks refused it: nothing written, the grant not spent
        raise AuthError(*_RELEASE_REFUSALS["changed"], "changed", code="changed") from None
    security_event("agency_commission_released", level=20, user_id=current.user.id, agency_id=agency_id,
                   count=len(body.donations), client_ip=client_ip(request))
    return {"release_id": str(release), "count": len(body.donations), "net_minor": body.net_minor,
            "currency": body.currency}
