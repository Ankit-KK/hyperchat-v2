"""/api/v1/auth — FastAPI-managed authentication (replaces Supabase Auth)."""

from urllib.parse import quote, urlsplit

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from app.auth.dependencies import (
    CurrentUser,
    auth_service,
    clear_session_cookie,
    client_ip,
    optional_user,
    require_admin,
    require_user,
    set_session_cookie,
)
from app.auth.service import AuthError, public_user
from app.auth.tokens import new_token, sign_payload, verify_payload
from app.core.config import Settings
from app.core.origins import OriginError, normalize_origin
from app.stepup.actions import StepUp, step_up, uid

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])
OAUTH_COOKIE = "__Host-hc_oauth"


class LoginIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=1024)


class EmailIn(BaseModel):
    email: str = Field(max_length=254)


class ResetIn(BaseModel):
    token: str = Field(max_length=256)
    new_password: str = Field(max_length=1024)


class ChangeIn(BaseModel):
    current_password: str = Field(max_length=1024)
    new_password: str = Field(max_length=1024)


class InviteIn(BaseModel):
    email: str = Field(max_length=254)
    role: str = "streamer"
    streamer_id: str | None = None


class AcceptIn(BaseModel):
    token: str = Field(max_length=256)
    password: str = Field(max_length=1024)
    username: str | None = Field(default=None, max_length=50)


class PublicUser(BaseModel):
    """app.auth.service.public_user: the signed-in account as every frontend sees it."""
    id: str
    email: str
    username: str | None
    role: str
    streamer_id: str | None


class SignedIn(BaseModel):
    """The session bootstrap: who is signed in, plus the CSRF token to send with every write."""
    user: PublicUser
    csrf_token: str


def _signed_in(response: Response, request: Request, user, issued) -> dict:
    set_session_cookie(response, auth_service(request), issued.token, issued.session)
    return {"user": public_user(user), "csrf_token": issued.csrf_token}


@router.post("/login", response_model=SignedIn)
async def login(body: LoginIn, request: Request, response: Response) -> dict:
    svc = auth_service(request)
    if not svc.origin_allowed(request.headers.get("origin")):  # login CSRF protection
        raise AuthError(403, "Request origin not allowed", "bad_origin")
    user, issued = await svc.login(body.email, body.password, client_ip(request), request.headers.get("user-agent"),
                                   request.headers.get("origin"))
    return _signed_in(response, request, user, issued)


@router.get("/session", response_model=SignedIn)
async def session(request: Request, current: CurrentUser | None = Depends(optional_user)) -> dict:
    if current is None:
        raise AuthError(401, "Not signed in", "no_session")
    return {"user": public_user(current.user), "csrf_token": auth_service(request).csrf_token(current.session)}


@router.post("/logout")
async def logout(request: Request, response: Response, current: CurrentUser = Depends(require_user)) -> dict:
    svc = auth_service(request)
    await svc.logout(current.session)
    clear_session_cookie(response, svc)
    return {"success": True}


@router.post("/logout-all")
async def logout_all(request: Request, response: Response, current: CurrentUser = Depends(require_user)) -> dict:
    svc = auth_service(request)
    revoked = await svc.logout_all(current.user)
    clear_session_cookie(response, svc)
    return {"success": True, "sessions_revoked": revoked}


@router.post("/password/forgot", status_code=202)
async def forgot(body: EmailIn, request: Request, background: BackgroundTasks) -> dict:
    # The reset email (and the account lookup behind it) runs after this response is sent (security audit F11).
    await auth_service(request).request_reset(body.email, client_ip(request), background.add_task)
    return {"message": "If an account exists for this email, a reset link has been sent."}


@router.post("/password/reset")
async def reset(body: ResetIn, request: Request) -> dict:
    await auth_service(request).reset_password(body.token, body.new_password, client_ip(request))
    return {"message": "Password has been reset. You can now sign in with your new password."}


class EmailVerifyIn(BaseModel):
    token: str = Field(max_length=256)


@router.post("/email/verify")
async def verify_email(body: EmailVerifyIn, request: Request) -> dict:
    """Migration 0051: redeem the link sent by a sign-in or a resend (single use, 1 hour). 400 with code
    email_not_verified when the link is unknown, used, replaced by a newer one or expired."""
    await auth_service(request).verify_email(body.token, client_ip(request))
    return {"status": "verified", "message": "Your email is confirmed. You can now sign in."}


@router.post("/email/resend", status_code=202)
async def resend_verification(body: EmailIn, request: Request, background: BackgroundTasks) -> dict:
    """Migration 0051: a new link for an unverified account. Always 202 with the same body (no enumeration)."""
    await auth_service(request).resend_verification(body.email, client_ip(request), background.add_task)
    return {"message": "If this email needs confirming, a new link has been sent."}


@router.post("/password/change")
async def change(body: ChangeIn, request: Request, current: CurrentUser = Depends(require_user)) -> dict:
    await auth_service(request).change_password(current.user, current.session, body.current_password,
                                                body.new_password, client_ip(request))
    return {"success": True}


@router.post("/invites", status_code=201)
async def create_invite(body: InviteIn, request: Request, current: CurrentUser = Depends(require_admin),
                        stepup: StepUp = Depends(step_up("admin.invite"))) -> dict:
    # Step-up applies to invitations that carry authority: an admin, or an account linked to a creator (S3: the
    # database guards both; an ordinary invitation needs none). Parameters as the database stores them.
    grant = None
    if body.role == "admin" or body.streamer_id is not None:
        grant = stepup.bind("invite", {"email": (body.email or "").strip().lower(), "role": body.role,
                                       "streamer_id": uid(body.streamer_id)})
    return await auth_service(request).create_invite(current.user, body.email, body.role, body.streamer_id, grant)


@router.post("/invites/accept", response_model=SignedIn)
async def accept_invite(body: AcceptIn, request: Request, response: Response) -> dict:
    svc = auth_service(request)
    if not svc.origin_allowed(request.headers.get("origin")):
        raise AuthError(403, "Request origin not allowed", "bad_origin")
    user, issued = await svc.accept_invite(body.token, body.password, body.username, client_ip(request),
                                           request.headers.get("user-agent"))
    return _signed_in(response, request, user, issued)


def _safe_path(path: str | None) -> bool:
    return bool(path) and path.startswith("/") and not path.startswith("//") and "\\" not in path


def _safe_redirect(target: str | None, settings: Settings) -> str:
    """G3: the absolute Google sign-in success target. A relative path (the original safe-path rule) lands on the
    dashboard URL; an absolute URL only when its origin is allow-listed (HYPERCHAT_GOOGLE_REDIRECT_ORIGINS, default
    the dashboard URL's origin) and its path passes the same rule; anything else falls back to the dashboard host's
    root ("/dashboard" there is the frontend's internal path segment, which answers 404)."""
    base = settings.dashboard_link_url
    if _safe_path(target):
        return base + target
    try:
        parts = urlsplit(target or "")
        origin = normalize_origin(f"{parts.scheme}://{parts.netloc}")
    except (OriginError, ValueError):
        return base + "/"
    path = parts.path or "/"
    if origin not in settings.google_redirect_tier or not _safe_path(path) or parts.fragment:
        return base + "/"
    return origin + path + (f"?{parts.query}" if parts.query else "")


@router.get("/google/start")
async def google_start(request: Request, redirect: str | None = None) -> RedirectResponse:
    svc = auth_service(request)
    if svc.google is None:
        raise AuthError(404, "Google sign-in is not enabled", "google_disabled")
    state, nonce, verifier = new_token(24), new_token(24), new_token(48)
    target = _safe_redirect(redirect, svc.settings)
    cookie = sign_payload(svc.secret, {"s": state, "n": nonce, "v": verifier, "r": target}, 600)
    resp = RedirectResponse(svc.google.authorization_url(state, nonce, verifier), status_code=302)
    resp.set_cookie(OAUTH_COOKIE, cookie, max_age=600, path="/", secure=True, httponly=True, samesite="lax")
    return resp


@router.get("/google/callback")
async def google_callback(request: Request, code: str | None = None, state: str | None = None,
                          error: str | None = None) -> RedirectResponse:
    svc = auth_service(request)
    payload = verify_payload(svc.secret, request.cookies.get(OAUTH_COOKIE))

    def fail(reason: str) -> RedirectResponse:
        # The auth host's sign-in page is its root: "/auth" is the frontend's internal path segment (answers 404)
        resp = RedirectResponse(f"{svc.settings.auth_link_url}/?error={quote(reason)}", status_code=302)
        resp.delete_cookie(OAUTH_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
        return resp

    if error or not code:
        return fail("google_cancelled")
    if payload is None or not state or payload.get("s") != state:
        return fail("invalid_state")
    try:
        user, issued = await svc.google_login(code, payload["v"], payload["n"], client_ip(request),
                                              request.headers.get("user-agent"))
    except AuthError as exc:
        return fail(exc.reason)
    # The signed cookie holds the target /google/start checked; one issued before G3 holds a relative path.
    target = payload.get("r") or ""
    resp = RedirectResponse(target if target.startswith("https://") or target.startswith("http://")
                            else _safe_redirect(target, svc.settings), status_code=302)
    set_session_cookie(resp, svc, issued.token, issued.session)
    resp.delete_cookie(OAUTH_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return resp

