"""Realtime (Phase 9): Pusher private-channel authorization and client configuration. See app.realtime.auth.

  POST /api/v1/realtime/pusher/auth           OBS token -> overlay channels; session + CSRF -> dashboard
  GET  /api/v1/realtime/config?streamer=slug  {key, cluster, auth_endpoint}
  GET  /api/v1/dashboard/streamers/{streamer}/realtime   {key, cluster, auth_endpoint, channel}: this session's
       own dashboard channel (NV-4b); the same access as every dashboard route
"""

import json
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.auth.dependencies import auth_service, client_ip, enforce_csrf, optional_user, require_admin_assurance
from app.authz.dependencies import StreamerAccess, require_streamer_access
from app.legal.access import require_legal_acceptance
from app.realtime.auth import RATE_CONFIG, RATE_IP, RealtimeService
from app.security.dependencies import SecurityError
from app.security.request_limits import obs_token_refused
from app.security.obs_token import is_obs_origin_allowed, own_origin, validate_obs_token

router = APIRouter(prefix="/api/v1/realtime", tags=["realtime"])
dashboard_router = APIRouter(prefix="/api/v1/dashboard/streamers/{streamer}", tags=["realtime"])


class DashboardRealtime(BaseModel):
    key: str
    cluster: str
    auth_endpoint: str
    channel: str  # subscribe to exactly this name: it is this session's, and only it is published to (NV-4b)
MAX_BODY = 2048
NO_STORE = {"Cache-Control": "no-store"}


def _service(request: Request) -> RealtimeService:
    service = getattr(request.app.state, "realtime", None)
    if service is None:
        raise SecurityError(503, "Realtime is not available", "realtime_unavailable")
    return service


async def _fields(request: Request) -> tuple[str, str]:
    """socket_id and channel_name from a form (pusher-js default) or JSON body."""
    body = await request.body()
    if len(body) > MAX_BODY:
        raise SecurityError(413, "Request too large", "body_too_large")
    try:
        if (request.headers.get("content-type") or "").split(";")[0].strip() == "application/json":
            data = json.loads(body or b"{}")
            data = data if isinstance(data, dict) else {}
        else:
            data = {k: v[0] for k, v in parse_qs(body.decode(), max_num_fields=10).items()}
    except (ValueError, UnicodeDecodeError):
        raise SecurityError(400, "Invalid request", "bad_body") from None
    socket_id, channel = data.get("socket_id"), data.get("channel_name")
    if not isinstance(socket_id, str) or not isinstance(channel, str):
        raise SecurityError(400, "Invalid request", "bad_body")
    return socket_id, channel


@router.post("/pusher/auth")
async def pusher_auth(request: Request):
    svc = _service(request)
    svc.require_available()
    token = request.headers.get("x-obs-token") or request.query_params.get("token") or ""
    if not token:  # one with a token already passed app.obs.gate, and has a limit of its own in authorize_obs: many
        await svc.limit(f"ip:{client_ip(request)}", RATE_IP)  # overlays behind one address may reconnect together
    socket_id, channel = await _fields(request)
    has_session = bool(request.cookies.get(request.app.state.settings.session_cookie_name))
    if token and has_session:
        raise SecurityError(400, "Use one credential", "two_credentials")
    slug, suffix, tag = svc.parse(socket_id, channel)
    if token:
        if not is_obs_origin_allowed(request.headers.get("origin"), request.app.state.settings.overlay_tier,
                                     own_origin(request.headers.get("host"))):  # Phase 10: the API-served player
            raise SecurityError(403, "Request origin not allowed", "bad_origin")
        result = await validate_obs_token(svc.obs_tokens, token)
        if not result.ok:
            obs_token_refused()
            raise SecurityError(401, "Invalid or missing OBS token", result.error or "invalid_token")
        body = await svc.authorize_obs(token, result.token_info, socket_id, channel, slug, suffix, tag)
    else:
        current = await optional_user(request)
        if current is None:
            raise SecurityError(401, "Not signed in", "no_session")
        enforce_csrf(request, auth_service(request), current.session,
                     admin=current.user.role == "admin")  # AuthError 403 (bad_origin / bad_csrf)
        body = await svc.authorize_session(current.user, socket_id, channel, slug, suffix,
                                           assure_admin=lambda: require_admin_assurance(request, current.session),
                                           require_legal=lambda: require_legal_acceptance(request, current.user),
                                           tag=tag, session_id=current.session.id)
    return JSONResponse(body, headers=NO_STORE)


@router.get("/config")
async def realtime_config(request: Request, streamer: str = ""):
    svc = _service(request)
    svc.require_available()
    await svc.limit(f"ip:{client_ip(request)}", RATE_CONFIG)
    return JSONResponse(await svc.config(streamer), headers={"Cache-Control": "public, max-age=300"})


@dashboard_router.get("/realtime", response_model=DashboardRealtime)
async def dashboard_realtime(request: Request, access: StreamerAccess = Depends(require_streamer_access)) -> dict:
    """The Pusher config and this session's own dashboard channel. Losing access (logout, revoked or expired session,
    removed link, owner transfer, deactivation, lost admin role or assurance) stops delivery to it at the next event."""
    svc = _service(request)
    svc.require_available()
    await svc.limit(f"user:{access.current.user.id}", RATE_CONFIG)
    return await svc.dashboard_config(access.streamer.slug, access.current.session.id)
