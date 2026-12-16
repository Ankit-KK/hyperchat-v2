"""Creator dashboard API (Phase 5): /api/v1/dashboard/streamers/{streamer}/..., /api/v1/me/terms (the legal
documents, migration 0091) and the read-only onboarding checklist /api/v1/me/onboarding (app.onboarding.checklist).

Creator routes depend on require_streamer_access (owner, linked account or admin; an unclaimed creator
is admin-only; every account but an administrator needs its legal records, app.legal.access); POST/PATCH/DELETE also
pass require_user's Origin + CSRF check. Responses on these
paths are never cached (install_no_store).
"""

from typing import Literal

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import StreamingResponse

from app.auth.dependencies import CurrentUser, require_user
from app.authz.dependencies import StreamerAccess, require_streamer_access
from app.core.errors import ApiError
from app.dashboard import csv_export
from app.dashboard.models import (
    BannedDonorList,
    CreatorAgency,
    DashboardSettings,
    DisplayNameResult,
    DisplayNameUpdate,
    DonationPage,
    DonationStats,
    ModerationRequest,
    ModerationResult,
    Moderator,
    ModeratorCreate,
    ModeratorList,
    ModeratorPermissionsPatch,
    ModeratorPermissionsResult,
    ModeratorRemoval,
    QueuePage,
    SettingsPatch,
    SettingsUpdate,
    TermsRecord,
    TermsStatus,
    UnbanResult,
)
from app.dashboard.service import DashboardService
from app.legal import access as legal
from app.soundboard.models import DonationMedia
from app.onboarding import checklist

dashboard_router = APIRouter(prefix="/api/v1/dashboard/streamers/{streamer}", tags=["dashboard"])
me_router = APIRouter(prefix="/api/v1/me", tags=["dashboard"])


def is_private_path(path: str) -> bool:
    """Dashboard and terms paths: per-user data that no browser or proxy may cache."""
    return (path == "/api/v1/dashboard" or path.startswith("/api/v1/dashboard/")
            or path == "/api/v1/me/terms" or path.startswith("/api/v1/me/terms/")
            or path == "/api/v1/me/onboarding")


def install_no_store(app: FastAPI) -> None:
    """Cache-Control: no-store on every dashboard/terms response. Runs outside the exception handlers,
    so validation (422), authorization (401/403) and business errors (400/404/409) get it too."""

    @app.middleware("http")
    async def _no_store(request: Request, call_next):
        response = await call_next(request)
        if is_private_path(request.url.path):
            response.headers["Cache-Control"] = "no-store"
        return response


def _service(request: Request) -> DashboardService:
    service = getattr(request.app.state, "dashboard", None)
    if service is None:
        raise ApiError(503, "Service unavailable", "dashboard_not_configured")
    return service


# ── G1 settings ─────────────────────────────────────────────────────────────────

@dashboard_router.get("/settings", response_model=DashboardSettings)
async def read_settings(request: Request,
                        access: StreamerAccess = Depends(require_streamer_access)) -> DashboardSettings:
    return await _service(request).settings(access)


@dashboard_router.patch("/settings", response_model=SettingsUpdate)
async def update_settings(body: SettingsPatch, request: Request,
                          access: StreamerAccess = Depends(require_streamer_access)) -> SettingsUpdate:
    return await _service(request).update_settings(access, body.changes())


@dashboard_router.put("/name", response_model=DisplayNameResult)
async def change_display_name(body: DisplayNameUpdate, request: Request,
                              access: StreamerAccess = Depends(require_streamer_access)) -> DisplayNameResult:
    return await _service(request).change_display_name(access, body.name)


# ── G2 donations ────────────────────────────────────────────────────────────────

@dashboard_router.get("/donations", response_model=DonationPage)
async def list_donations(request: Request, limit: int = Query(20, ge=1, le=100), cursor: str | None = None,
                         access: StreamerAccess = Depends(require_streamer_access)) -> DonationPage:
    return await _service(request).donations(access, limit=limit, cursor=cursor)


@dashboard_router.post("/donations/{donation_id}/media", response_model=DonationMedia)
async def donation_media(donation_id: str, request: Request,
                         access: StreamerAccess = Depends(require_streamer_access)) -> DonationMedia:
    """Short-lived playable URLs for one donation (the list returns identifiers only)."""
    playback = getattr(request.app.state, "playback", None)
    if playback is None:
        raise ApiError(503, "Service unavailable", "media_not_configured")
    return DonationMedia(**await playback.donation_media(access, donation_id))


@dashboard_router.get("/donations/stats", response_model=DonationStats)
async def donation_stats(request: Request,
                         access: StreamerAccess = Depends(require_streamer_access)) -> DonationStats:
    return await _service(request).donation_stats(access)


@dashboard_router.get("/donations/export.csv", response_class=StreamingResponse,
                      responses={200: {"content": {"text/csv": {}}, "description": "CSV attachment"}})
async def export_donations(request: Request, start: str | None = Query(None, alias="from"),
                           end: str | None = Query(None, alias="to"),
                           access: StreamerAccess = Depends(require_streamer_access)) -> StreamingResponse:
    # Rows are fetched first (the pooled connection is released), then encoded while streaming.
    filename, rows = await _service(request).export_donations(access, start, end)
    return StreamingResponse(csv_export.encode(rows), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})


# ── Agency partnership ──────────────────────────────────────────────────────────

@dashboard_router.get("/agency", response_model=CreatorAgency)
async def creator_agency(request: Request,
                         access: StreamerAccess = Depends(require_streamer_access)) -> CreatorAgency:
    """The creator's own agency and the partnership's status and dates; never a commission figure or a reason."""
    return await _service(request).agency(access)


# ── G3 moderation ───────────────────────────────────────────────────────────────

@dashboard_router.get("/moderation/queue", response_model=QueuePage)
async def moderation_queue(request: Request, status: Literal["pending", "approved", "rejected", "all"] = "pending",
                           limit: int = Query(50, ge=1, le=100), cursor: str | None = None,
                           access: StreamerAccess = Depends(require_streamer_access)) -> QueuePage:
    return await _service(request).moderation.queue(access, status=status, limit=limit, cursor=cursor)


@dashboard_router.get("/moderation/banned-donors", response_model=BannedDonorList)
async def banned_donors(request: Request,
                        access: StreamerAccess = Depends(require_streamer_access)) -> BannedDonorList:
    return await _service(request).moderation.banned_donors(access)


@dashboard_router.post("/moderation/banned-donors/{ban_id}/unban", response_model=UnbanResult)
async def unban_donor(ban_id: str, request: Request,
                      access: StreamerAccess = Depends(require_streamer_access)) -> UnbanResult:
    return await _service(request).moderation.unban(access, ban_id)


@dashboard_router.post("/donations/{donation_id}/moderation", response_model=ModerationResult)
async def moderate_donation(donation_id: str, body: ModerationRequest, request: Request,
                            access: StreamerAccess = Depends(require_streamer_access)) -> ModerationResult:
    return await _service(request).moderation.moderate(access, donation_id, body.action, body.reason)


# ── G4 moderators ───────────────────────────────────────────────────────────────

@dashboard_router.get("/moderators", response_model=ModeratorList)
async def list_moderators(request: Request,
                          access: StreamerAccess = Depends(require_streamer_access)) -> ModeratorList:
    return await _service(request).moderators(access)


@dashboard_router.post("/moderators", response_model=Moderator, status_code=201)
async def add_moderator(body: ModeratorCreate, request: Request,
                        access: StreamerAccess = Depends(require_streamer_access)) -> Moderator:
    return await _service(request).add_moderator(access, body)


@dashboard_router.patch("/moderators/{moderator_id}", response_model=ModeratorPermissionsResult)
async def update_moderator(moderator_id: str, body: ModeratorPermissionsPatch, request: Request,
                           access: StreamerAccess = Depends(require_streamer_access)) -> ModeratorPermissionsResult:
    return await _service(request).update_moderator(access, moderator_id, body)


@dashboard_router.delete("/moderators/{moderator_id}", response_model=ModeratorRemoval)
async def remove_moderator(moderator_id: str, request: Request,
                           access: StreamerAccess = Depends(require_streamer_access)) -> ModeratorRemoval:
    return await _service(request).remove_moderator(access, moderator_id)


# ── G5 legal documents (the signed-in account's own records, migration 0091; open without acceptance) ─────────

@me_router.get("/terms", response_model=TermsStatus)
async def terms_status(request: Request, current: CurrentUser = Depends(require_user)) -> TermsStatus:
    return await legal.status(request, current.user)


@me_router.post("/terms/accept", response_model=TermsStatus)
async def accept_terms(body: TermsRecord, request: Request,
                       current: CurrentUser = Depends(require_user)) -> TermsStatus:
    """Terms (action 'accepted'): the account's own explicit acceptance of the version and hash it was shown."""
    return await legal.record(request, current, body.document_key, body.version, body.sha256, "accepted",
                              request.headers.get("user-agent"))


@me_router.post("/terms/acknowledge", response_model=TermsStatus)
async def acknowledge_notice(body: TermsRecord, request: Request,
                             current: CurrentUser = Depends(require_user)) -> TermsStatus:
    """Notices (Privacy Policy, Refund Policy; action 'acknowledged'): presented and reviewed. Never consent."""
    return await legal.record(request, current, body.document_key, body.version, body.sha256, "acknowledged",
                              request.headers.get("user-agent"))


# ── Onboarding Stage 5 Phase A: the read-only checklist (owner or linked account; nothing activates) ─────────

@me_router.get("/onboarding")
async def my_onboarding(request: Request, current: CurrentUser = Depends(require_user)) -> dict:
    state = request.app.state
    admin, kyc = getattr(state, "admin", None), getattr(state, "kyc", None)
    if admin is None:
        raise ApiError(503, "Onboarding is unavailable right now. Please try again later.", "admin_not_configured")
    creators = await checklist.creator_checklist(
        state.db.connection, user_id=current.user.id, linked_streamer_id=current.user.streamer_id,
        environment=kyc.environment if kyc else None, accounts=admin.payment_accounts)
    if not creators:
        raise ApiError(403, "Only a creator's owner or linked account has an onboarding checklist", "not_creator_member")
    return {"creators": creators}
