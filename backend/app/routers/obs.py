"""OBS audio playback (Phase 10). See app.obs and docs/obs-audio.md.

OBS (OBS token: x-obs-token header, or ?token= for the Media Source URL; Origin absent, allowlisted or the API's own):
  GET  /api/v1/obs/session        the player's start-up data (creator, Pusher config, poll interval)
  GET  /api/v1/obs/overlay-config overlay display settings of the TOKEN's creator (= settings-updated)
  GET  /api/v1/obs/leaderboard    {enabled, top_donor{name, total_amount_inr}|null} of the TOKEN's creator
  GET  /api/v1/obs/alerts/current {alert: {event, data}|null}: the alert a just connected overlay may have missed
  POST /api/v1/obs/audio/claim    atomic queue pop -> 200 {donation_id, kind, audio_url, display} | 204 (Retry-After)
  POST /api/v1/obs/donations/{id}/picture  the alerts overlay: one signed donor picture of an alert playing now
  GET  /api/v1/obs/audio/next     the same claim for an OBS Media Source -> 302 to the audio file | 204 (P10-D8)
  GET  /obs/player, /obs/player.js the browser-source audio player (token in the URL #fragment, never sent)
Dashboard (owner / linked account / admin; changes need Origin + CSRF):
  POST   /api/v1/dashboard/streamers/{streamer}/obs-tokens              create (the token is in the URLs)
  GET    /api/v1/dashboard/streamers/{streamer}/obs-tokens              list (never the token)
  DELETE /api/v1/dashboard/streamers/{streamer}/obs-tokens/{token_id}   revoke now
  POST   /api/v1/dashboard/streamers/{streamer}/obs-tokens/{token_id}/reveal   the links again (owner only, Q-42)
  GET    /api/v1/dashboard/streamers/{streamer}/obs-tokens/confirm/google     a fresh Google sign-in first (Q-126)
Google (the confirmation's callback, app.obs.confirm):
  GET    /api/v1/dashboard/obs-links/google/callback
  POST   /api/v1/dashboard/streamers/{streamer}/donations/{donation_id}/replay
"""

from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app.authz.dependencies import StreamerAccess, require_streamer_access
from app.audio.silence import silent_mp3
from app.auth.tokens import sign_payload, verify_payload
from app.core.errors import ApiError
from app.obs import confirm
from app.obs.media import SILENCE_PATH
from app.obs.service import ObsService
from app.security.dependencies import ObsCaller, require_obs_token
from app.security.obs_token import own_origin

obs_router = APIRouter(prefix="/api/v1/obs", tags=["obs"])
dashboard_router = APIRouter(prefix="/api/v1/dashboard/streamers/{streamer}", tags=["dashboard"])
player_router = APIRouter(tags=["obs"])
NO_STORE = {"Cache-Control": "no-store"}
STATIC = Path(__file__).resolve().parents[1] / "obs" / "static"


def _service(request: Request) -> ObsService:
    service = getattr(request.app.state, "obs", None)
    if service is None:
        raise ApiError(503, "OBS playback is not available", "obs_unavailable")
    return service


def _no_content(retry_after: int | None) -> Response:
    headers = dict(NO_STORE)
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return Response(status_code=204, headers=headers)


@obs_router.get("/session")
async def obs_session(request: Request, caller: ObsCaller = Depends(require_obs_token)):
    return JSONResponse(await _service(request).session(caller), headers=NO_STORE)


@obs_router.get("/overlay-config")
async def overlay_config(request: Request, caller: ObsCaller = Depends(require_obs_token)):
    return JSONResponse(await _service(request).overlay_config(caller, request.app.state.security.obs_tokens),
                        headers=NO_STORE)


@obs_router.get("/leaderboard")
async def leaderboard(request: Request, caller: ObsCaller = Depends(require_obs_token)):
    return JSONResponse(await _service(request).leaderboard(caller, request.app.state.security.obs_tokens),
                        headers=NO_STORE)


@obs_router.get("/alerts/current")
async def current_alert(request: Request, caller: ObsCaller = Depends(require_obs_token)):
    """The token's creator's newest alert of the last 30 seconds as its realtime event, or null."""
    return JSONResponse(await _service(request).current_alert(caller, request.app.state.security.obs_tokens),
                        headers=NO_STORE)


@obs_router.post("/audio/claim")
async def claim_audio(request: Request, caller: ObsCaller = Depends(require_obs_token)):
    service = _service(request)
    result = await service.claim(caller)
    if result.item is None:
        return _no_content(result.retry_after)
    return JSONResponse(service.claim_body(result), headers=NO_STORE)


@obs_router.post("/donations/{donation_id}/picture")
async def donation_picture(donation_id: str, request: Request, caller: ObsCaller = Depends(require_obs_token)):
    """The alerts overlay: one signed donor picture (120 s) for an alert being played now, or 404."""
    return JSONResponse(await _service(request).picture(caller, donation_id), headers=NO_STORE)


@obs_router.get("/audio/next")
async def next_audio(request: Request, caller: ObsCaller = Depends(require_obs_token)):
    """OBS Media Source compatibility (legacy get-current-audio): a 302 to the static audio file, or 204."""
    result = await _service(request).claim(caller)
    if result.item is None:
        return _no_content(result.retry_after)
    return RedirectResponse(result.item.audio_url, status_code=302, headers=NO_STORE)


@dashboard_router.post("/obs-tokens", status_code=201)
async def create_obs_token(request: Request, access: StreamerAccess = Depends(require_streamer_access)):
    api_base = own_origin(request.headers.get("host")) or str(request.base_url)
    return JSONResponse(await _service(request).create_token(access, api_base), status_code=201)


@dashboard_router.get("/obs-tokens")
async def list_obs_tokens(request: Request, access: StreamerAccess = Depends(require_streamer_access)):
    return await _service(request).list_tokens(access)


STATE_PURPOSE, CONFIRM_PURPOSE = "obs-link-google-state", "obs-link-confirm"  # never the sign-in's OAuth cookie


def _google_confirm(request: Request):
    """(Google client, its confirmation callback, the signing secret) when the Q-126 switch is on; None otherwise."""
    auth = getattr(request.app.state, "auth", None)
    settings = getattr(auth, "settings", None)
    if auth is None or auth.google is None or not getattr(settings, "obs_link_google_confirm_enabled", False) \
            or not settings.obs_link_google_redirect_uri:
        return None
    return auth.google, settings.obs_link_google_redirect_uri, auth.secret


def _coded(exc: ApiError) -> JSONResponse:
    """A refusal of these routes with its reason code, as signups do: the dashboard offers the Google confirmation
    only for the reasons a fresh Google sign-in answers. No link, cookie or identity is ever in it."""
    return JSONResponse({"error": exc.error, "code": exc.reason}, status_code=exc.status, headers=NO_STORE)


def _signed(request: Request, cookie: str, purpose: str) -> dict | None:
    google = _google_confirm(request)
    payload = verify_payload(google[2], request.cookies.get(cookie)) if google else None
    return payload if payload is not None and payload.get("p") == purpose else None


@dashboard_router.post("/obs-tokens/{token_id}/reveal")
async def reveal_obs_link(token_id: str, request: Request, access: StreamerAccess = Depends(require_streamer_access)):
    api_base = own_origin(request.headers.get("host")) or str(request.base_url)
    google = _google_confirm(request) is not None
    try:
        body = await _service(request).reveal_link(access, token_id, api_base,
                                                   _signed(request, confirm.CONFIRM_COOKIE, CONFIRM_PURPOSE), google)
    except ApiError as exc:
        return _coded(exc)
    resp = JSONResponse(body, headers=NO_STORE)
    resp.delete_cookie(confirm.CONFIRM_COOKIE, path=confirm.CONFIRM_PATH, secure=True, httponly=True,
                       samesite="strict")  # spent: the browser forgets it too
    return resp


@dashboard_router.get("/obs-tokens/confirm/google")
async def start_google_confirmation(request: Request, access: StreamerAccess = Depends(require_streamer_access)):
    google = _google_confirm(request)
    try:
        if google is None:
            raise ApiError(404, "Google confirmation is not enabled", "obs_link_google_confirm_disabled")
        url, state = await _service(request).google_confirm_start(access, google[0], google[1])
    except ApiError as exc:
        return _coded(exc)
    resp = RedirectResponse(url, status_code=302, headers=NO_STORE)
    resp.set_cookie(confirm.STATE_COOKIE, sign_payload(google[2], {**state, "p": STATE_PURPOSE}, confirm.STATE_SECONDS),
                    max_age=confirm.STATE_SECONDS, path=confirm.CALLBACK_PATH, secure=True, httponly=True,
                    samesite="lax")  # lax: Google's redirect back is a top-level navigation from another site
    return resp


@player_router.get(confirm.CALLBACK_PATH)
async def google_confirmation_callback(request: Request, code: str | None = None, state: str | None = None):
    google = _google_confirm(request)
    if google is None:
        return _coded(ApiError(404, "Google confirmation is not enabled", "obs_link_google_confirm_disabled"))
    target = request.app.state.auth.settings.dashboard_link_url + "/"
    try:
        conf = await _service(request).google_confirm_callback(
            _signed(request, confirm.STATE_COOKIE, STATE_PURPOSE), code, state, google[0], google[1])
    except ApiError as exc:
        resp = RedirectResponse(f"{target}?obs_link_confirm={exc.reason}", status_code=302, headers=NO_STORE)
    else:
        resp = RedirectResponse(f"{target}?obs_link_confirm=done", status_code=302, headers=NO_STORE)
        resp.set_cookie(confirm.CONFIRM_COOKIE,
                        sign_payload(google[2], {**conf, "p": CONFIRM_PURPOSE}, confirm.CONFIRM_SECONDS),
                        max_age=confirm.CONFIRM_SECONDS, path=confirm.CONFIRM_PATH, secure=True, httponly=True,
                        samesite="strict")
    resp.delete_cookie(confirm.STATE_COOKIE, path=confirm.CALLBACK_PATH, secure=True, httponly=True, samesite="lax")
    return resp


@dashboard_router.delete("/obs-tokens/{token_id}")
async def revoke_obs_token(token_id: str, request: Request, access: StreamerAccess = Depends(require_streamer_access)):
    return await _service(request).revoke_token(access, token_id)


@dashboard_router.post("/donations/{donation_id}/replay")
async def replay_donation_audio(donation_id: str, request: Request,
                                access: StreamerAccess = Depends(require_streamer_access)):
    return await _service(request).replay(access, donation_id)


def _csp(request: Request) -> str:
    settings = request.app.state.settings
    # media is a signed URL on the S3 endpoint (the bucket has no public address); the silent file is this API's own
    media = f"'self' {settings.r2_endpoint_url}/" if settings.r2_public_base and settings.r2_endpoint_url else "'self'"
    return ("default-src 'none'; script-src 'self'; connect-src 'self' wss://*.pusher.com; "
            f"media-src {media}; style-src 'self'; img-src 'none'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'")


@player_router.get("/obs/player")
async def obs_player(request: Request):
    return Response((STATIC / "player.html").read_bytes(), media_type="text/html; charset=utf-8",
                    headers={"Content-Security-Policy": _csp(request), "Cache-Control": "no-cache",
                             "X-Robots-Tag": "noindex"})


@player_router.get(SILENCE_PATH)
async def obs_silence():
    """The silent file (4 KB, generated; no storage, no token): the autoplay check and silent alerts."""
    return Response(silent_mp3(), media_type="audio/mpeg", headers={"Cache-Control": "public, max-age=86400"})


@player_router.get("/obs/player.js")
async def obs_player_js():
    return Response((STATIC / "player.js").read_bytes(), media_type="text/javascript; charset=utf-8",
                    headers={"Cache-Control": "no-cache"})


@player_router.get("/obs/player.css")
async def obs_player_css():
    return Response((STATIC / "player.css").read_bytes(), media_type="text/css; charset=utf-8",
                    headers={"Cache-Control": "no-cache"})
