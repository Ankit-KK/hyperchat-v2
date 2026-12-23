"""The agency profile (Partner Program 11.14, migration 0119): /api/v1/agency/profile for the agency owner (its own
organisation only, access 'full'), and a read for administrators. See app.agency.profile and docs/agency-program.md.

Agency routes answer only an agency session from the agency tier; writes also need its CSRF token. The portal's
restricted allow-list (app.agency.auth.RESTRICTED_ROUTES) does not list these routes, so a restricted agency gets
403 agency_restricted. Every response is no-store (the logo link is a signed URL).
"""

import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from psycopg.rows import dict_row

from app.agency.auth import AgencyPrincipal, require_agency
from app.agency.profile import ProfilePatch, read_logo, read_profile, update_profile, upload_logo
from app.auth.dependencies import CurrentUser, require_admin
from app.auth.service import AuthError

portal_profile_router = APIRouter(prefix="/api/v1/agency/profile", tags=["agency"])
admin_profile_router = APIRouter(prefix="/api/v1/admin/agencies", tags=["agency"])
NO_STORE = {"Cache-Control": "no-store"}
LOGO_ANSWER = {"response_class": Response, "responses": {200: {"content": {"image/webp": {}}, "description": "The logo"}}}


def _logo(data: bytes | None) -> Response:
    if data is None:
        raise AuthError(404, "No logo", "not_found")
    # no ETag or Last-Modified either: nothing for a cache, and nothing derived from the object's key
    return Response(data, media_type="image/webp",
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


def _agency_id(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise AuthError(404, "Agency not found", "not_found") from None


def _answer(body: dict) -> JSONResponse:
    return JSONResponse(body, headers=NO_STORE)


async def _own(request: Request, principal: AgencyPrincipal) -> dict:
    profile = await read_profile(request, principal.agency_id)
    if profile is None:
        raise AuthError(404, "Profile not found", "not_found")
    return profile


@portal_profile_router.get("")
async def get_profile(request: Request, principal: AgencyPrincipal = Depends(require_agency)) -> JSONResponse:
    """The signed-in owner's own agency profile (never another agency's)."""
    return _answer({"profile": await _own(request, principal)})


@portal_profile_router.patch("")
async def patch_profile(body: ProfilePatch, request: Request,
                        principal: AgencyPrincipal = Depends(require_agency)) -> JSONResponse:
    """Change the website, social links, description or the one contact; only what is sent changes. The organisation's
    name and everything verification relies on are not fields here (422). `changed` names the fields that did change."""
    try:
        patch = body.database_patch()
    except ValueError as exc:
        raise AuthError(422, str(exc), "bad_request") from None
    changed = await update_profile(request, principal, patch)
    return _answer({"profile": await _own(request, principal), "changed": changed})


@portal_profile_router.get("/logo", **LOGO_ANSWER)
async def get_logo(request: Request, principal: AgencyPrincipal = Depends(require_agency)) -> Response:
    """The signed-in owner's own logo as an image (404 without one), for the portal page to show."""
    return _logo(await read_logo(request, principal.agency_id, f"agency:{principal.agency_id}"))


@portal_profile_router.put("/logo")
async def put_logo(request: Request, principal: AgencyPrincipal = Depends(require_agency)) -> JSONResponse:
    """Set or replace the logo: the request body is the image (JPEG, PNG or WebP up to 5 MB), validated and re-encoded
    as a creator's profile picture is, stored privately and shown as a signed link valid ten minutes."""
    await upload_logo(request, principal)
    return _answer({"profile": await _own(request, principal), "changed": ["logo"]})


@admin_profile_router.get("/{agency_id}/profile")
async def admin_get_profile(agency_id: str, request: Request,
                            current: CurrentUser = Depends(require_admin)) -> JSONResponse:
    """An agency's profile and the recent changes (when, and which fields: never a value)."""
    agency_id = _agency_id(agency_id)
    profile = await read_profile(request, agency_id)
    if profile is None:
        raise AuthError(404, "Agency not found", "not_found")
    async with request.app.state.db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT created_at, fields FROM public.agency_profile_events WHERE agency_id = %s "
                          "ORDER BY created_at DESC, id LIMIT 50", (agency_id,))
        changes = [{"at": r["created_at"].isoformat(), "fields": list(r["fields"])} for r in await cur.fetchall()]
    return _answer({"profile": profile, "changes": changes})


@admin_profile_router.get("/{agency_id}/logo", **LOGO_ANSWER)
async def admin_get_logo(agency_id: str, request: Request,
                         current: CurrentUser = Depends(require_admin)) -> Response:
    """An agency's logo as an image (404 without one, or without the agency)."""
    return _logo(await read_logo(request, _agency_id(agency_id), f"user:{current.user.id}"))
