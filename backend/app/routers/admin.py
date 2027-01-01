"""/api/v1/admin — user, invite and creator administration (admins only; CSRF on every change).

Invites are still created with POST /api/v1/auth/invites (with streamer_id to give the invitee a new creator).
"""

from hashlib import sha256
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from app.admin.service import AdminService
from app.auth.dependencies import CurrentUser, client_ip, require_admin
from app.auth.service import AuthError
from app.payments import lost_reversals, provider_cases
from app.payments.accounts import health_report
from app.payments.attempts import AttemptStore
from app.payments.razorpay import PAYMENT_ID
from app.payments.stripe import PAYMENT_INTENT
from app.security.audit import security_event
from app.stepup.actions import StepUp, step_up, uid
from app.stepup.grants import Grant, StepUpRequired

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


class UserPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["streamer", "admin", "user"] | None = None
    is_active: bool | None = None
    streamer_id: str | None = None  # explicit null unlinks the account from its creator


class CreatorCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")  # never user_id, status or other columns: those are not settable here
    slug: StrictStr = Field(max_length=64)
    name: StrictStr = Field(max_length=200)
    razorpay_account: Literal["primary"]  # required and explicit (D12); D6 retired "secondary"
    brand_color: StrictStr | None = Field(default=None, max_length=7)
    order_prefix: StrictStr | None = Field(default=None, max_length=14)


class SoundboardEligibility(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


class CreatorsClassify(BaseModel):
    model_config = ConfigDict(extra="forbid")
    creator_ids: list[UUID] = Field(min_length=1, max_length=100)
    classification: Literal["real", "test"]
    reason: StrictStr = Field(min_length=1, max_length=500)


class OwnerTransfer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: StrictStr = Field(max_length=64)
    expected_owner_id: StrictStr = Field(max_length=64)


class EmailChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: StrictStr = Field(max_length=320)  # at most 254 once trimmed (the service checks)


class CreatorStatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_status: Literal["pending", "active", "suspended"]  # compare-and-set: a stale request changes nothing
    reason: StrictStr | None = Field(default=None, max_length=500)


class ApplicationApprove(CreatorCreate):
    """The pending creator to create for an approved application (the same rules as POST /admin/creators), except
    that the Razorpay account defaults to "primary" (Q1, owner 2026-11-25; reverses D12 for approvals only)."""
    razorpay_account: Literal["primary"] = "primary"


class ApplicationReject(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: StrictStr = Field(max_length=500)


class ApplicationNote(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: StrictStr | None = Field(default=None, max_length=2000)


class OwnerAssign(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: StrictStr = Field(max_length=64)


def _creator_params(svc: AdminService, body: CreatorCreate) -> dict:
    """The step-up parameters of a new creator (S3: what the database reads back from the inserted row)."""
    fields = svc.creator_fields(body.model_dump())
    return {"slug": fields["streamer_slug"], "name": fields["streamer_name"],
            "razorpay_account": fields["razorpay_account"]}


def admin_service(request: Request) -> AdminService:
    service = getattr(request.app.state, "admin", None)
    if service is None:
        raise AuthError(503, "Administration is not configured", "admin_not_configured")
    return service


@router.get("/users")
async def list_users(request: Request, q: str | None = Query(None, max_length=254),
                     role: str | None = None, active: bool | None = None,
                     limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=100_000),
                     current: CurrentUser = Depends(require_admin)) -> dict:
    return await admin_service(request).list_users(query=q, role=role, active=active, limit=limit, offset=offset)


@router.get("/users/{user_id}")
async def get_user(user_id: str, request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    """One account by id: only its id, email, role and is_active, to name it before a change that takes an id."""
    return await admin_service(request).account(user_id)


@router.patch("/users/{user_id}")
async def update_user(user_id: str, body: UserPatch, request: Request,
                      current: CurrentUser = Depends(require_admin),
                      stepup: StepUp = Depends(step_up("admin.user.change"))) -> dict:
    changes = {k: getattr(body, k) for k in body.model_fields_set}
    if not changes:
        raise AuthError(400, "Nothing to change", "empty_patch")
    if ("role" in changes and changes["role"] is None) or ("is_active" in changes and changes["is_active"] is None):
        raise AuthError(400, "role and is_active cannot be null", "null_field")
    svc, key, grant = admin_service(request), uid(user_id), None
    if stepup.presented is not None or stepup.enforcement == "active":  # S3: the account's resulting privileges
        before = (await svc.repo.user(key) if key else None) or {}
        after = {k: before.get(k) for k in ("role", "is_active", "streamer_id")}
        after.update({k: uid(v) if k == "streamer_id" else v for k, v in changes.items()})
        grant = stepup.bind(f"user:{key or user_id}", after)
    return await svc.update_user(current, user_id, changes, grant)


@router.put("/users/{user_id}/email")
async def change_user_email(user_id: str, body: EmailChange, request: Request,
                            current: CurrentUser = Depends(require_admin),
                            stepup: StepUp = Depends(step_up("admin.user.email"))) -> dict:
    """D11: correct a user's email (admin recovery). Revokes sessions, burns reset links, removes Google links."""
    grant = stepup.bind(f"user:{uid(user_id) or user_id}", {"email": body.email.strip().lower()})  # as stored
    return await admin_service(request).change_email(current, user_id, body.email, client_ip(request), grant)


@router.post("/users/{user_id}/sessions/revoke")
async def revoke_user_sessions(user_id: str, request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    return await admin_service(request).revoke_sessions(current, user_id)


class CaptureResolution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Literal["refunded", "not_charged", "duplicate"]
    refund_id: StrictStr | None = Field(None, pattern=r"^rfnd_[A-Za-z0-9]{1,40}$")


def _approval(stepup: StepUp, payment_id: str, case: dict, outcome: dict) -> Grant:
    """The passkey grant for exactly this case and outcome (Q-111), required in draft enforcement too."""
    target, params = f"payment:{payment_id}", {**case, **outcome}
    grant = stepup.bind(target, params)
    if grant is None:
        raise StepUpRequired(stepup.action, target, params)
    return grant


_RESOLVE_ERRORS = {"not_authorized": (403, "Not allowed"), "bad_request": (400, "Invalid resolution"),
                   "not_found": (404, "No open captured-without-donation payment with this id"),
                   "already_confirmed": (409, "The refund of this payment is already confirmed"),
                   "rate_limited": (429, "Too many resolutions in the last hour")}


@router.post("/payments/captured-without-donation/{payment_id}/resolve")
async def resolve_captured_without_donation(payment_id: str, body: CaptureResolution, request: Request,
                                            current: CurrentUser = Depends(require_admin),
                                            stepup: StepUp = Depends(step_up("payment.capture.resolve"))) -> dict:
    """Mark a captured-without-donation payment resolved (admin + CSRF + passkey), audited as an append-only alert row
    with the admin's id and reason. The refund itself is MANUAL in the Razorpay dashboard: this records it, never
    refunds. 'refunded' needs the Razorpay refund id. Step-up payment.capture.resolve on payment:{id}, always required;
    the 403 answer names the exact parameters. A payment whose refund is confirmed is refused (409)."""
    admin_service(request)  # 503 without a database
    if not PAYMENT_ID.match(payment_id):
        raise AuthError(404, "Not found", "not_found")
    if (body.reason == "refunded") != (body.refund_id is not None):
        raise AuthError(400, "A refund id is required exactly when the reason is 'refunded'", "invalid_resolution")
    store = AttemptStore(request.app.state.db.connection)
    found, code = await store.refund_case(payment_id), None
    if found is None or found[1]["resolved_at"] is not None:
        code = "not_found"
    elif found[1]["operator_confirmed_at"] is not None:
        code = "already_confirmed"
    if code is None:
        grant = _approval(stepup, payment_id, found[0], {"resolution": body.reason, "refund_id": body.refund_id})
        row = await store.resolve_capture(payment_id, resolution=body.reason, refund_id=body.refund_id, grant=grant)
        code = row["result"]
    if code != "resolved":
        raise AuthError(*_RESOLVE_ERRORS[code], code)
    security_event("admin_capture_resolved", user_id=current.user.id, payment_id=payment_id, reason=body.reason)
    return {"payment_id": payment_id, "reason": body.reason, "refund_id": body.refund_id, "resolution_id": row["id"],
            "resolved_at": row["at"]}


class RefundConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # one line: a passkey approval signs it, and the signed form refuses control characters
    reason: StrictStr = Field(min_length=1, max_length=500, pattern=r"^[^\x00-\x1f]+$")
    # Razorpay: the rfnd_ id; Stripe (P-5): a re_ id or the partner's reference (the database checks it per provider)
    reference: StrictStr = Field(min_length=1, max_length=120)


_REFUND_ERRORS = {"not_authorized": (403, "Not allowed"), "bad_request": (400, "Invalid confirmation"),
                  "not_found": (404, "No refund is queued for this payment"),
                  "not_queued": (409, "This payment is already confirmed, resolved or refunded"),
                  "bad_reference": (400, "The refund reference does not fit this payment's provider")}


@router.post("/payments/refund-queue/{payment_id}/confirm")
async def confirm_queued_refund(payment_id: str, body: RefundConfirmation, request: Request,
                                current: CurrentUser = Depends(require_admin),
                                stepup: StepUp = Depends(step_up("payment.refund.confirm"))) -> dict:
    """OD-A3 (a): an operator confirms a queued refund (a duplicate capture on a paid donation intent) was made
    (Razorpay) or asked of the partner (Stripe, P-5). Admin + CSRF + passkey; one append-only row recording who, when,
    why and the reference. Moves the payment to operator_confirmed only: 'refunded' needs signed refund evidence. Never
    refunds. Step-up payment.refund.confirm on payment:{id}, always required; the 403 answer names the exact
    parameters."""
    admin_service(request)  # 503 without a database
    if not (PAYMENT_ID.match(payment_id) or PAYMENT_INTENT.match(payment_id)):
        raise AuthError(404, "Not found", "not_found")
    reason = body.reason.strip()
    if not reason:
        raise AuthError(400, "Invalid confirmation", "bad_request")
    store = AttemptStore(request.app.state.db.connection)
    found, code = await store.refund_case(payment_id), None
    if found is None:
        code = "not_found"
    elif found[1]["state"] != "queued":
        code = "not_queued"
    if code is None:
        grant = _approval(stepup, payment_id, found[0], {"reason": reason, "reference": body.reference})
        row = await store.confirm_refund(payment_id, reason=reason, reference=body.reference, grant=grant)
        code = row["result"]
    if code != "confirmed":
        raise AuthError(*_REFUND_ERRORS[code], code)
    security_event("admin_refund_confirmed", user_id=current.user.id, payment_id=payment_id)
    return {"payment_id": payment_id, "state": "operator_confirmed", "confirmation_id": row["id"],
            "confirmed_at": row["at"], "confirmed_by": row["actor"], "reference": body.reference}


@router.post("/creators", status_code=201)
async def create_creator(body: CreatorCreate, request: Request, current: CurrentUser = Depends(require_admin),
                         stepup: StepUp = Depends(step_up("creator.create"))) -> dict:
    svc = admin_service(request)
    grant = stepup.bind("creator:new", _creator_params(svc, body))
    return await svc.create_creator(current, body.model_dump(), grant)


@router.post("/creators/{streamer_id}/owner")
async def assign_creator_owner(streamer_id: str, body: OwnerAssign, request: Request,
                               current: CurrentUser = Depends(require_admin),
                               stepup: StepUp = Depends(step_up("creator.owner.assign"))) -> dict:
    grant = stepup.bind(f"creator:{uid(streamer_id) or streamer_id}", {"user_id": uid(body.user_id)})
    return await admin_service(request).assign_creator_owner(current, streamer_id, body.user_id, grant)


@router.post("/creators/{streamer_id}/owner/transfer")
async def transfer_creator_owner(streamer_id: str, body: OwnerTransfer, request: Request,
                                 current: CurrentUser = Depends(require_admin),
                                 stepup: StepUp = Depends(step_up("creator.owner.transfer"))) -> dict:
    """D13: move a claimed creator to another active user; the previous owner is unlinked and signed out."""
    grant = stepup.bind(f"creator:{uid(streamer_id) or streamer_id}",
                        {"user_id": uid(body.user_id), "expected_owner_id": uid(body.expected_owner_id)})
    return await admin_service(request).transfer_creator_owner(current, streamer_id, body.user_id,
                                                               body.expected_owner_id, client_ip(request), grant)


async def _status(action: str, streamer_id: str, body: CreatorStatusChange, request: Request, current: CurrentUser,
                  stepup: StepUp | None = None):
    grant = (stepup.bind(f"creator:{uid(streamer_id) or streamer_id}", {"expected_status": body.expected_status})
             if stepup is not None else None)
    return await admin_service(request).change_creator_status(current.user, streamer_id, action, body.expected_status,
                                                              body.reason, client_ip(request), grant)


@router.post("/creators/{streamer_id}/activate")
async def activate_creator(streamer_id: str, body: CreatorStatusChange, request: Request,
                           current: CurrentUser = Depends(require_admin),
                           stepup: StepUp = Depends(step_up("creator.activate"))) -> dict:
    """pending -> active, by hand (step-up creator.activate). Automatic activation (migration 0042) is the worker's
    alone, only while the operator switch is on and every onboarding condition holds (docs/onboarding.md)."""
    return await _status("activate", streamer_id, body, request, current, stepup)


@router.post("/creators/{streamer_id}/suspend")
async def suspend_creator(streamer_id: str, body: CreatorStatusChange, request: Request,
                          current: CurrentUser = Depends(require_admin)) -> dict:
    """active -> suspended: hidden like an unknown creator and refuses new donations; nothing else changes."""
    return await _status("suspend", streamer_id, body, request, current)


@router.post("/creators/{streamer_id}/reactivate")
async def reactivate_creator(streamer_id: str, body: CreatorStatusChange, request: Request,
                             current: CurrentUser = Depends(require_admin),
                             stepup: StepUp = Depends(step_up("creator.reactivate"))) -> dict:
    """suspended -> active, only if the creator could accept donations again (else 409 with the reason)."""
    return await _status("reactivate", streamer_id, body, request, current, stepup)


def application_service(request: Request):
    service = getattr(request.app.state, "applications", None)
    if service is None:
        raise AuthError(503, "Administration is not configured", "admin_not_configured")
    return service


@router.get("/applications")
async def list_applications(request: Request, status: str = "submitted", limit: int = Query(50, ge=1, le=200),
                            offset: int = Query(0, ge=0, le=100_000),
                            current: CurrentUser = Depends(require_admin)) -> dict:
    """Creator applications (the public signup form), newest first; status: submitted (default), legacy_unreviewed,
    approved, rejected or all."""
    return await application_service(request).search(status=status, limit=limit, offset=offset)


@router.get("/applications/{signup_id}")
async def get_application(signup_id: str, request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    """One application with its review history and latest invitation."""
    return await application_service(request).get(signup_id)


@router.post("/applications/{signup_id}/approve")
async def approve_application(signup_id: str, body: ApplicationApprove, request: Request,
                              current: CurrentUser = Depends(require_admin),
                              stepup: StepUp = Depends(step_up("application.approve"))) -> dict:
    """Approve and create the creator, PENDING (never active), in one transaction; a repeat approval is 409.
    razorpay_account may be omitted: it defaults to "primary" (Q1, reverses D12 here; it must still be configured)."""
    svc = application_service(request)
    params = await svc.approval_params(signup_id, _creator_params(svc.admin, body))  # NV-3: + the applicant's email
    grant = stepup.bind(f"application:{uid(signup_id) or signup_id}", params)
    return await svc.approve(current.user, signup_id, body.model_dump(), client_ip(request), grant)


@router.post("/applications/{signup_id}/reject")
async def reject_application(signup_id: str, body: ApplicationReject, request: Request,
                             current: CurrentUser = Depends(require_admin),
                             stepup: StepUp = Depends(step_up("application.reject"))) -> dict:
    """Needs a passkey approval of exactly this reason, in draft too: without one the answer is 403 step_up_required
    with what to approve."""
    return await application_service(request).reject(current.user, signup_id, body.reason, client_ip(request), stepup)


@router.post("/applications/{signup_id}/reopen")
async def reopen_application(signup_id: str, body: ApplicationNote, request: Request,
                             current: CurrentUser = Depends(require_admin),
                             stepup: StepUp = Depends(step_up("application.reopen"))) -> dict:
    """rejected -> submitted, with an optional note."""
    grant = stepup.bind(f"application:{uid(signup_id) or signup_id}", {})  # the note only annotates: not bound
    return await application_service(request).reopen(current.user, signup_id, body.note, client_ip(request), grant)


@router.post("/applications/{signup_id}/notes")
async def note_application(signup_id: str, body: ApplicationNote, request: Request,
                           current: CurrentUser = Depends(require_admin)) -> dict:
    """An internal review note (admins only; never shown to the applicant)."""
    return await application_service(request).note(current.user, signup_id, body.note, client_ip(request))


@router.post("/applications/{signup_id}/invite")
async def invite_application(signup_id: str, request: Request, current: CurrentUser = Depends(require_admin),
                             stepup: StepUp = Depends(step_up("application.invite"))) -> dict:
    """Send (or resend: the previous open link is revoked) the applicant's account invitation; accepting it makes
    them the owner of the application's still-unclaimed creator. Q3 (owner 2026-11-25): no passkey grant is
    required here, in any step-up state: without one the invitation is issued by migration 0038's
    onboarding_issue_invite on hyperchat_lifecycle; a presented one is consumed and claimed as before
    (docs/onboarding.md)."""
    target = f"application:{uid(signup_id) or signup_id}"
    grant = stepup.bind(target, {}) if stepup.presented is not None else None
    return await application_service(request).invite(current.user, signup_id, client_ip(request), grant)


@router.put("/creators/{streamer_id}/soundboard")
async def set_creator_soundboard(streamer_id: str, body: SoundboardEligibility, request: Request,
                                 current: CurrentUser = Depends(require_admin),
                                 stepup: StepUp = Depends(step_up("creator.soundboard"))) -> dict:
    """Custom Soundboard eligibility only (D3); the owner must still accept the current terms."""
    grant = stepup.bind(f"creator:{uid(streamer_id) or streamer_id}", {"enabled": body.enabled})
    return await admin_service(request).set_soundboard_eligibility(current, streamer_id, body.enabled, grant)


_CLASSIFY_REFUSALS = {
    "not_authorized": (403, "Only an active administrator can classify creators"),
    "bad_request": (400, "Name each creator once (1 to 100) and choose real or test"),
    "reason_required": (400, "reason is required (at most 500 characters)"),
    "not_found": (404, "A creator in the list was not found: nothing was changed"),
    "unchanged": (409, "A creator in the list already has this classification: nothing was changed"),
    "step_up_required": (403, "Approve this action with your passkey"),
}


@router.post("/creators/classification")
async def classify_creators(body: CreatorsClassify, request: Request, current: CurrentUser = Depends(require_admin),
                            stepup: StepUp = Depends(step_up("creator.classify"))) -> dict:
    """Mark 1 to 100 named creators real or test, all or none (migration 0110). Public statistics count only creators
    marked real; nothing else reads it. Step-up creator.classify, required even in draft, on creators:{SHA-256 of the
    ids, sorted and joined by ','} with {classification, creators: how many}: another list or value needs another one."""
    ids = sorted(str(c) for c in body.creator_ids)
    target = f"creators:{sha256(','.join(ids).encode()).hexdigest()}"
    params = {"classification": body.classification, "creators": len(ids)}
    grant = stepup.bind(target, params)
    if grant is None:  # as 0082
        raise StepUpRequired("creator.classify", target, params)
    result = await admin_service(request).repo.classify_creators(ids, current.user.id, body.classification, body.reason,
                                                                 grant)
    if result != "classified":
        status, message = _CLASSIFY_REFUSALS[result]
        raise AuthError(status, message, result)
    for creator_id in ids:  # one each: the record to apply again after a restore (docs/backup-recovery.md)
        security_event("creator_classified", level=20, user_id=current.user.id, streamer_id=creator_id,
                       reason=body.classification, client_ip=client_ip(request))
    return {"classification": body.classification, "creator_ids": ids}


@router.get("/payments/health")
async def payment_health(request: Request, response: Response, current: CurrentUser = Depends(require_admin)) -> dict:
    """D7: is the Razorpay account usable? The same cached probe as checkout (no order, no payment); names and
    states only, never a key, secret or Razorpay response."""
    payments = getattr(request.app.state, "payments", None)
    if payments is None:
        raise AuthError(503, "Payments are not configured", "payments_not_configured")
    report = await health_report(payments.accounts, payments.health)
    security_event("payment_health_checked", level=20, user_id=current.user.id, reason=report["status"])
    response.headers["Cache-Control"] = "no-store"
    return report


@router.get("/invites")
async def list_invites(request: Request, status: str = "pending", limit: int = Query(50, ge=1, le=200),
                       offset: int = Query(0, ge=0, le=100_000),
                       current: CurrentUser = Depends(require_admin)) -> dict:
    return await admin_service(request).list_invites(status=status, limit=limit, offset=offset)


@router.post("/invites/{invite_id}/revoke")
async def revoke_invite(invite_id: str, request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    return await admin_service(request).revoke_invite(current, invite_id)


# Q92-G5: a refund or dispute whose signed event is lost; 9159: what a "closed" dispute meant. Routes are added one by one: FastAPI 0.142 keeps a
# nested include_router as one opaque entry, which code that walks router.routes for each method cannot read.
for _route in [*lost_reversals.router.routes, *provider_cases.router.routes]:
    router.add_api_route(_route.path, _route.endpoint, methods=sorted(_route.methods), name=_route.name)
