"""POST /api/v1/public/signups: register interest in becoming a creator (legacy SignupDialog).

Public: no cookies, but the request must come from a trusted frontend Origin and is rate limited per IP.
A repeated email gets the same answer as a new one, so the endpoint cannot be used to find out who signed up
(legacy said "This email is already registered"; deliberate difference, see docs/backend-completion-checklist.md).

Migration 0051 (owner 2026-11-29): an application reaches the admin queue and the auto-invite loop only once its
email is confirmed. The form stores it unconfirmed and emails a single-use link valid for 1 hour (after the response,
within a per-address limit); POST /signups/confirm redeems it; POST /signups/resend asks for a new one. Every answer
is the same whether or not the address already has an application.
"""

import psycopg
from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.auth.dependencies import client_ip
from app.auth.email import render
from app.auth.tokens import email_throttle_key, new_hex_token, sha256_hex
from app.core.errors import ApiError
from app.public.signups import SignupRepository, SignupRequest
from app.security.audit import security_event

router = APIRouter(prefix="/api/v1/public", tags=["public"])
RATE = ("signup:create", 5, 3600)  # bucket, requests, seconds per IP
CONFIRM_RATE = ("signup:confirm", 20, 3600)  # link redemptions per IP
RESEND_RATE = ("signup:resend", 10, 3600)  # resend requests per IP
EMAIL_RATE = ("signup:confirm-email", 3, 3600)  # confirmation emails per address (the #200 fold) per hour
CONFIRM_TTL_MINUTES = 60  # owner: 1 hour, as for password resets
UNAVAILABLE = ApiError(503, "Signups are unavailable right now. Please try again later.", "signups_unavailable")
BAD_LINK = "This confirmation link is invalid or has expired. Submit the form again to get a new one."
NO_STORE = {"Cache-Control": "no-store"}


class SignupTokenIn(BaseModel):
    token: str = Field(max_length=256)


class SignupEmailIn(BaseModel):
    email: str = Field(max_length=255)


def _guard_for(bucket: tuple[str, int, int]):
    async def guard(request: Request) -> SignupRepository:
        """Trusted Origin, then the per-IP rate limit of `bucket`; runs before the body is validated."""
        ip = client_ip(request)
        origin = request.headers.get("origin")
        if not origin or origin not in request.app.state.settings.donor_tier:
            security_event("signup_rejected", reason="bad_origin", client_ip=ip)
            raise ApiError(403, "Request origin not allowed", "bad_origin")
        repo = getattr(request.app.state, "signups", None)
        if repo is None:
            raise UNAVAILABLE
        try:
            allowed = await request.app.state.auth.repo.hit_rate_limit(f"ip:{ip}", *bucket)
        except psycopg.Error:
            security_event("signup_failed", reason="database_error", client_ip=ip)
            raise UNAVAILABLE from None
        if not allowed:
            security_event("signup_rejected", reason="rate_limited", client_ip=ip)
            raise ApiError(429, "Too many signups. Please try again later.", "rate_limited")
        return repo
    return guard


_guard = _guard_for(RATE)
_confirm_guard = _guard_for(CONFIRM_RATE)
_resend_guard = _guard_for(RESEND_RATE)


async def send_confirmation(request: Request, repo: SignupRepository, signup_id: str, email: str,
                            ip: str | None) -> None:
    """After the response: a new link for an unconfirmed application, within the per-address limit. Never raises;
    failures are audit events without the address, token or link."""
    try:
        auth = request.app.state.auth
        if not await auth.repo.hit_rate_limit(f"email:{sha256_hex(email_throttle_key(email))}", *EMAIL_RATE):
            security_event("signup_confirmation_not_sent", reason="address_rate_limited", client_ip=ip)
            return
        token = new_hex_token(32)
        to = await repo.create_confirm_token(signup_id, sha256_hex(token), CONFIRM_TTL_MINUTES)
        if to is None:
            return  # confirmed or purged meanwhile
        url = f"{request.app.state.settings.auth_link_url}/confirm-application?token={token}"
        await auth.sender.send(render("confirm-application", to, url))
        security_event("signup_confirmation_sent", level=20, signup_id=signup_id, client_ip=ip)
    except Exception as exc:  # noqa: BLE001 - background work: log and stop
        security_event("signup_confirmation_failed", level=40, reason=type(exc).__name__, client_ip=ip)


@router.post("/signups", status_code=201)
async def create_signup(body: SignupRequest, request: Request, background: BackgroundTasks,
                        repo: SignupRepository = Depends(_guard)):
    ip = client_ip(request)
    try:
        pending = await repo.add(body)  # new, repeated or already confirmed: the same answer (no enumeration)
    except psycopg.Error:
        security_event("signup_failed", reason="database_error", client_ip=ip)
        raise UNAVAILABLE from None
    if pending:
        background.add_task(send_confirmation, request, repo, pending, body.email, ip)
    return JSONResponse({"status": "received"}, status_code=201, headers=NO_STORE)


@router.post("/signups/confirm")
async def confirm_signup(body: SignupTokenIn, request: Request, repo: SignupRepository = Depends(_confirm_guard)):
    """Redeem a confirmation link (single use, 1 hour). 400 with code email_not_verified when it is unknown, used,
    replaced by a newer one or expired."""
    ip = client_ip(request)
    try:
        outcome, signup_id = await repo.confirm(sha256_hex(body.token or ""))
    except psycopg.Error:
        security_event("signup_failed", reason="database_error", client_ip=ip)
        raise UNAVAILABLE from None
    if outcome == "confirmed":
        security_event("signup_confirmed", level=20, signup_id=signup_id, client_ip=ip)
        return JSONResponse({"status": "confirmed"}, headers=NO_STORE)
    if outcome == "expired":
        security_event("signup_confirmation_expired", level=20, signup_id=signup_id, client_ip=ip)
    return JSONResponse({"error": BAD_LINK, "code": "email_not_verified"}, status_code=400, headers=NO_STORE)


async def _resend_after_response(request: Request, repo: SignupRepository, email: str, ip: str | None) -> None:
    try:
        signup_id = await repo.unconfirmed_id(email)
    except Exception as exc:  # noqa: BLE001 - background work: log and stop
        security_event("signup_confirmation_failed", level=40, reason=type(exc).__name__, client_ip=ip)
        return
    if signup_id:
        await send_confirmation(request, repo, signup_id, email, ip)


@router.post("/signups/resend", status_code=202)
async def resend_confirmation(body: SignupEmailIn, request: Request, background: BackgroundTasks,
                              repo: SignupRepository = Depends(_resend_guard)):
    """A new confirmation link for an unconfirmed application. Always 202 with the same body (no enumeration)."""
    email = (body.email or "").strip().lower()
    if email:
        background.add_task(_resend_after_response, request, repo, email, client_ip(request))
    return JSONResponse({"status": "received"}, status_code=202, headers=NO_STORE)
