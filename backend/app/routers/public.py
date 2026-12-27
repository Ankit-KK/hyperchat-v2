"""Public read API (Phase 4): /api/v1/public/streamers/{slug}/... and /api/v1/metrics/*; D5: GET /api/v1/public/config
(static contact details and the Discord invite, from settings; there is no contact-form submission API).

Anonymous donor-page data only: profile, pricing, soundboard, goal (also the tokenless legacy goal overlay).
OBS overlay settings and the leaderboard are OBS-token data (/api/v1/obs/overlay-config, /api/v1/obs/leaderboard);
full creator settings are session-protected dashboard data.

No authentication, no cookies; GET only except POST /{slug}/sounds/play (one short-lived preview URL, no-store,
limited in app.soundboard.playback). Each route declares its response model (fixed field set) and a
Cache-Control header. Per-IP rate limiting is done by Nginx (deploy/nginx/snippets/hyperchat-public-*).
"""

import psycopg
from fastapi import APIRouter, Query, Request, Response

from app.auth.dependencies import client_ip
from app.core.errors import ApiError
from app.public.models import (
    AgencyCount,
    Goal,
    PublicConfig,
    PublicContact,
    PublicCreatorPage,
    PlatformMetrics,
    Pricing,
    PublicStreamer,
    ShowcaseMetrics,
    Soundboard,
)
from app.legal import viewer
from app.legal.viewer import ViewerTermsStatus
from app.public.service import PublicService
from app.security.audit import security_event
from app.soundboard.models import PlayRequest, PlayUrl

streamers_router = APIRouter(prefix="/api/v1/public/streamers", tags=["public"])
metrics_router = APIRouter(prefix="/api/v1/metrics", tags=["public"])
config_router = APIRouter(prefix="/api/v1/public", tags=["public"])

CACHE_SECONDS = {"profile": 60, "creators": 60, "pricing": 60, "soundboard": 60, "goal": 10,
                 "platform": 300, "showcase": 60, "agencies": 300, "config": 300, "legal": 60}


def _service(request: Request) -> PublicService:
    service = getattr(request.app.state, "public", None)
    if service is None:
        raise ApiError(503, "Service unavailable", "public_not_configured")
    return service


def _cache(response: Response, key: str) -> None:
    response.headers["Cache-Control"] = f"public, max-age={CACHE_SECONDS[key]}"


@streamers_router.get("", response_model=PublicCreatorPage)
async def creators(request: Request, response: Response, limit: int = Query(50, ge=1, le=200),
                   cursor: str | None = Query(None, max_length=100),
                   q: str | None = Query(None, max_length=64)) -> PublicCreatorPage:
    """E10 (G5): active creators only, ordered by slug; card fields only."""
    result = await _service(request).creators(limit, cursor, q)
    _cache(response, "creators")
    return result


@streamers_router.get("/{slug}", response_model=PublicStreamer)
async def profile(slug: str, request: Request, response: Response) -> PublicStreamer:
    result = await _service(request).profile(slug)
    _cache(response, "profile")
    return result


@streamers_router.get("/{slug}/pricing", response_model=Pricing)
async def streamer_pricing(slug: str, request: Request, response: Response,
                           currency: str = Query("INR", max_length=8)) -> Pricing:
    result = await _service(request).pricing(slug, currency)
    _cache(response, "pricing")
    return result


@streamers_router.get("/{slug}/soundboard", response_model=Soundboard)
async def streamer_soundboard(slug: str, request: Request, response: Response) -> Soundboard:
    result, complete = await _service(request).soundboard(slug, getattr(request.app.state, "hypersounds", None))
    if complete:
        _cache(response, "soundboard")
    else:  # what is buyable could not be read: do not keep "nothing" for a minute
        response.headers["Cache-Control"] = "no-store"
    return result


@streamers_router.get("/{slug}/goal", response_model=Goal)
async def goal(slug: str, request: Request, response: Response) -> Goal:
    result = await _service(request).goal(slug)
    _cache(response, "goal")
    return result


@metrics_router.get("/platform", response_model=PlatformMetrics)
async def platform_metrics(request: Request, response: Response) -> PlatformMetrics:
    result = await _service(request).platform_metrics()
    _cache(response, "platform")
    return result


@metrics_router.get("/showcase", response_model=ShowcaseMetrics)
async def showcase_metrics(request: Request, response: Response) -> ShowcaseMetrics:
    result = await _service(request).showcase_metrics()
    _cache(response, "showcase")
    return result


@metrics_router.get("/agencies", response_model=AgencyCount)
async def agency_count(request: Request, response: Response) -> AgencyCount:
    """The number of approved, active partner agencies; nothing else about them is public."""
    result = await _service(request).agency_count()
    _cache(response, "agencies")
    return result


@config_router.get("/config", response_model=PublicConfig)
async def public_config(request: Request, response: Response) -> PublicConfig:
    """D5: values validated at startup; no database, no session."""
    s = request.app.state.settings
    _cache(response, "config")
    return PublicConfig(contact=PublicContact(
        name=s.public_contact_name or None, email=s.public_contact_email or None,
        phones=[p for p in s.public_contact_phones.split(",") if p], discord_url=s.public_discord_url or None))


@streamers_router.post("/{slug}/sounds/play", response_model=PlayUrl)
async def play_sound(slug: str, body: PlayRequest, request: Request, response: Response) -> PlayUrl:
    """Anonymous preview. The Origin check only keeps other websites' pages out; it authenticates nobody."""
    playback = getattr(request.app.state, "playback", None)
    if playback is None:
        raise ApiError(503, "Service unavailable", "media_not_configured")
    origin = request.headers.get("origin")
    if not origin or origin not in request.app.state.settings.donor_tier:
        security_event("media_access_rejected", reason="bad_origin", client_ip=client_ip(request))
        raise ApiError(403, "Request origin not allowed", "bad_origin")
    result = await playback.public_preview(slug, body, client_ip(request))
    response.headers["Cache-Control"] = "no-store"
    return PlayUrl(**result)


@config_router.get("/legal/viewer-terms", response_model=ViewerTermsStatus)
async def viewer_terms(request: Request, response: Response) -> ViewerTermsStatus:
    """Migration 0092 (L-C): what the checkout page shows the donor and sends back (docs/legal-acceptance.md)."""
    db = getattr(request.app.state, "db", None)
    if db is None or not db.enabled:
        raise ApiError(503, "Service unavailable", "legal_not_configured")
    try:
        row = await viewer.current(db.connection)
    except psycopg.Error:
        raise ApiError(503, "Service unavailable", "legal_registry_unavailable") from None
    _cache(response, "legal")
    return viewer.status(row)
