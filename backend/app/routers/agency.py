"""Partner Program (agencies): the public application form and its admin review.

Not the ClipWave partner API (/api/v1/partner/*, app.routers.partners): no route here accepts an x-api-key, and no
ClipWave route accepts anything defined here.
"""

import psycopg
from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from app.agency.applications import AgencyApplicationRequest, AgencyApplicationService
from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.service import AuthError
from app.core.errors import ApiError
from app.security.audit import security_event
from app.security.refusals import anonymous_refusal
from app.stepup.actions import StepUp, step_up, uid

public_router = APIRouter(prefix="/api/v1/public", tags=["agency"])
admin_router = APIRouter(prefix="/api/v1/admin/agency-applications", tags=["agency"])
RATE = ("agency-application:create", 5, 3600)  # bucket, requests, seconds per IP
UNAVAILABLE = ApiError(503, "Agency applications are not open right now. Please try again later.",
                       "agency_applications_unavailable")
NO_STORE = {"Cache-Control": "no-store"}


class AgencyApplicationReject(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: StrictStr = Field(max_length=500)


class AgencyTermsDocument(BaseModel):
    version: str
    sha256: str


class AgencyTermsStatus(BaseModel):
    agency_terms: AgencyTermsDocument | None  # None: applications are closed


def _service(request: Request) -> AgencyApplicationService:
    service = getattr(request.app.state, "agency_applications", None)
    if service is None:
        raise AuthError(503, "Administration is not configured", "admin_not_configured")
    return service


async def _guard(request: Request) -> AgencyApplicationService:
    """Before the body is validated: a donor-tier Origin, then the per-IP rate limit (as POST /signups)."""
    ip = client_ip(request)
    origin = request.headers.get("origin")
    if not origin or origin not in request.app.state.settings.donor_tier:
        anonymous_refusal("agency_application_rejected", "bad_origin", ip)
        raise ApiError(403, "Request origin not allowed", "bad_origin")
    service = getattr(request.app.state, "agency_applications", None)
    if service is None:
        raise UNAVAILABLE
    try:
        allowed = await request.app.state.auth.repo.hit_rate_limit(f"ip:{ip}", *RATE)
    except psycopg.Error:
        security_event("agency_application_failed", reason="database_error", client_ip=ip)
        raise UNAVAILABLE from None
    if not allowed:
        anonymous_refusal("agency_application_rejected", "rate_limited", ip)
        raise ApiError(429, "Too many applications. Please try again later.", "rate_limited")
    return service


@public_router.get("/legal/agency-terms")
async def agency_terms(request: Request, response: Response) -> AgencyTermsStatus:
    """The Partner Program terms an application must accept now, by version and text hash (never the text); null while
    applications are closed because no terms are configured."""
    settings = request.app.state.settings
    response.headers.update(NO_STORE)
    if not (settings.agency_terms_version and settings.agency_terms_sha256):
        return AgencyTermsStatus(agency_terms=None)
    return AgencyTermsStatus(agency_terms=AgencyTermsDocument(version=settings.agency_terms_version,
                                                             sha256=settings.agency_terms_sha256))


@public_router.post("/agency-applications", status_code=201)
async def create_agency_application(body: AgencyApplicationRequest, request: Request, background: BackgroundTasks,
                                    service: AgencyApplicationService = Depends(_guard)):
    """Apply to the Partner Program. The terms accepted must be exactly the configured version and text hash. A
    repeat for an address with an open or approved application gets the same answer and stores nothing."""
    ip = client_ip(request)
    settings = request.app.state.settings
    if not (settings.agency_terms_version and settings.agency_terms_sha256):
        raise UNAVAILABLE
    if not body.accept_terms or (body.terms_version, body.terms_sha256) != (settings.agency_terms_version,
                                                                            settings.agency_terms_sha256):
        return JSONResponse({"error": "Accept the current Partner Program terms to apply", "code": "terms_not_accepted"},
                            status_code=400, headers=NO_STORE)  # the page reads the current terms again on this code
    try:
        created = await service.repo.add(body)
    except psycopg.Error:
        security_event("agency_application_failed", reason="database_error", client_ip=ip)
        raise UNAVAILABLE from None
    if created:
        security_event("agency_application_received", level=20, application_id=created, client_ip=ip)
    # for a repeat too: only the address's owner learns anything, and only after the response
    background.add_task(service.request_receipt, body.contact_email, ip, request.app.state.auth)
    return JSONResponse({"status": "received"}, status_code=201, headers=NO_STORE, background=background)


@admin_router.get("")
async def list_agency_applications(request: Request, status: str = "submitted",
                                   limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=100_000),
                                   current: CurrentUser = Depends(require_admin)) -> dict:
    """Agency applications, newest first; status: submitted (default), approved, rejected or all."""
    return await _service(request).search(status=status, limit=limit, offset=offset)


@admin_router.get("/{application_id}")
async def get_agency_application(application_id: str, request: Request,
                                 current: CurrentUser = Depends(require_admin)) -> dict:
    """One application with its review history and, once approved, its agency."""
    return await _service(request).get(application_id)


@admin_router.post("/{application_id}/approve")
async def approve_agency_application(application_id: str, request: Request,
                                     current: CurrentUser = Depends(require_admin),
                                     stepup: StepUp = Depends(step_up("agency.application.approve"))) -> dict:
    """Approve: one active agency is created in the same transaction. Grants no payout, rate or invoice right."""
    svc = _service(request)
    params = await svc.approval_params(application_id)
    grant = stepup.bind(f"agency-application:{uid(application_id) or application_id}", params)
    return await svc.approve(current.user, application_id, client_ip(request), grant)


@admin_router.post("/{application_id}/reject")
async def reject_agency_application(application_id: str, body: AgencyApplicationReject, request: Request,
                                    current: CurrentUser = Depends(require_admin),
                                    stepup: StepUp = Depends(step_up("agency.application.reject"))) -> dict:
    """Needs a passkey approval of exactly this reason, in draft too: without one the answer is 403 step_up_required
    with what to approve."""
    svc = _service(request)
    return await svc.reject(current.user, application_id, body.reason, client_ip(request), stepup)
