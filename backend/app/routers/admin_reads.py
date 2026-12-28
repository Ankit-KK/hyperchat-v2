"""/api/v1/admin read-only views for operators: creators, donations, payment integrity, jobs and the audit log
(admins only).

GET only, so no CSRF or step-up. Every answer is `Cache-Control: no-store`. Nothing here returns a key, token, hash,
password, job payload or job result.
"""

from datetime import UTC, date, datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict

from app import alerts, email_delivery
from app.admin import audit_log
from app.auth.dependencies import CurrentUser, require_admin
from app.auth.service import AuthError
from app.core.config import get_settings
from app.dashboard import validation as v
from app.dashboard.models import DonationItem, DonationPage
from app.jobs.queue import LISTED_KINDS, JobQueue
from app.onboarding import auto_activate, checklist
from app.payments import integrity
from app.payments.attempts import AttemptStore
from app.payments.repository import PaymentRepository
from app.routers.admin import admin_service


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/v1/admin", tags=["admin"], dependencies=[Depends(_no_store)])


class AdminDonationItem(DonationItem):
    streamer_slug: str


class AdminDonationPage(DonationPage):
    donations: list[AdminDonationItem]


@router.get("/creators")
async def list_creators(request: Request, q: str | None = Query(None, max_length=200),
                        status: Literal["pending", "active", "rejected", "suspended"] | None = None,
                        classification: Literal["real", "test", "unclassified"] | None = None,
                        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=100_000),
                        current: CurrentUser = Depends(require_admin)) -> dict:
    """Creators by slug; `q` matches the slug or name. `classification` (0110): real, test or null (not classified)."""
    rows, total = await admin_service(request).repo.list_creators(
        query=(q or "").strip() or None, status=status, classification=classification, limit=limit, offset=offset)
    return {"total": total, "limit": limit, "offset": offset, "creators": rows}


@router.get("/donations", response_model=AdminDonationPage)
async def list_donations(request: Request, streamer: str | None = Query(None, max_length=64),
                         limit: int = Query(50, ge=1, le=200), cursor: str | None = None,
                         current: CurrentUser = Depends(require_admin)) -> AdminDonationPage:
    """Paid donations of every creator (or one, `streamer` = slug), newest first, keyset paged by `cursor`."""
    rows = await admin_service(request).repo.list_donations(
        streamer_slug=streamer.strip().lower() if streamer else None, limit=limit + 1,
        after=v.cursor_position(cursor))
    items, next_cursor, has_more = v.keyset_page(rows, limit)
    return AdminDonationPage(donations=[AdminDonationItem(**r) for r in items], next_cursor=next_cursor,
                             has_more=has_more)


@router.get("/payments/integrity")
async def payment_integrity(request: Request, since: date | None = None,
                            current: CurrentUser = Depends(require_admin)) -> dict:
    """The payment-integrity-report CLI's report (disputes, refunds, accounting holds, refund snapshots), read-only,
    plus `needs_attention` (the CLI's exit 1)."""
    admin_service(request)  # 503 without a database
    repo = PaymentRepository(request.app.state.db.connection)  # each report is one READ ONLY transaction
    summary = integrity.report(await repo.integrity_report(since), await repo.accounting_report(),
                               await repo.refund_snapshot_report())
    summary["captured_without_donation"] = await alerts.Alerts(request.app.state.db.connection).open_captures()
    return {"read_only": True, "since": since.isoformat() if since else None, **summary,
            "needs_attention": integrity.needs_attention(summary)}


@router.get("/payments/captured-without-donation")
async def captured_without_donation(request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    """Money Razorpay captured (or authorized) on an order with no V2 donation (an unknown order, or an imported
    legacy order, never applied), not yet marked resolved, oldest first. Each must be refunded by hand in the Razorpay
    dashboard, then resolved with POST .../{payment_id}/resolve. Each row carries every value of the case that approval
    binds: account, id (alert_id), amount_paise (amount_minor), currency, imported_donation_id (donation_id), order_id,
    provider, refunded_paise (refunded_minor; 0: no signed refund on record)."""
    admin_service(request)  # 503 without a database
    return {"captured_without_donation": await alerts.Alerts(request.app.state.db.connection).open_captures()}


REFUND_QUEUE_VIEWS = {"open": ("queued", "operator_confirmed", "refund_partial"), "queued": ("queued",),
                      "operator_confirmed": ("operator_confirmed",), "refund_partial": ("refund_partial",),
                      "refunded": ("refunded",), "resolved": ("resolved",), "all": None}


RefundQueueView = Literal["open", "queued", "operator_confirmed", "refund_partial", "refunded", "resolved", "all"]


@router.get("/payments/refund-queue")
async def refund_queue(request: Request, state: RefundQueueView = "open",
                       limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=100_000),
                       current: CurrentUser = Depends(require_admin)) -> dict:
    """B5 (OD-A3 a): refunds queued for duplicate captures, oldest first. Default `open`: queued, operator_confirmed
    (asked of the partner, no signed refund yet: it stays listed, with evidence_overdue after 7 days) and
    refund_partial. Confirm one with POST .../{payment_id}/confirm."""
    admin_service(request)  # 503 without a database
    rows = await AttemptStore(request.app.state.db.connection).refund_queue(REFUND_QUEUE_VIEWS[state], limit, offset)
    return {"state": state, "limit": limit, "offset": offset, "refunds": rows}


@router.get("/jobs")
async def list_jobs(request: Request, status: Literal["queued", "running", "succeeded", "failed"] = "failed",
                    kind: str | None = None, limit: int = Query(50, ge=1, le=200),
                    offset: int = Query(0, ge=0, le=100_000), current: CurrentUser = Depends(require_admin)) -> dict:
    """Background jobs in one status (default failed), most recently finished first; never payloads or results."""
    if kind is not None and kind not in LISTED_KINDS:
        raise AuthError(400, "Invalid job kind", "bad_kind")
    admin_service(request)  # 503 without a database
    rows = await JobQueue(request.app.state.db.connection).list(status=status, kind=kind, limit=limit, offset=offset)
    return {"limit": limit, "offset": offset, "jobs": rows}


@router.get("/alerts")
async def list_alerts(request: Request, kind: str | None = None, delivered: bool | None = None,
                      limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=100_000),
                      current: CurrentUser = Depends(require_admin)) -> dict:
    """Operator failure alerts (docs/alerting.md), newest first: source, severity, kind, reason code, entity ids,
    created_at, notified_at (null = not delivered) and `delivery`: its status (pending_delivery, scheduled_retry with
    next_attempt_at, delivered, manual_resolution_required, manually_resolved with who, when and why), decided by the
    database rule the delivery itself follows; optionally one kind and/or delivered or not."""
    if kind is not None and kind not in alerts.KINDS:
        raise AuthError(400, "Invalid alert kind", "bad_kind")
    admin_service(request)  # 503 without a database
    rows = await alerts.Alerts(request.app.state.db.connection).list(kind=kind, delivered=delivered, limit=limit,
                                                                     offset=offset)
    return {"limit": limit, "offset": offset, "alerts": rows}


@router.get("/alert-delivery")
async def alert_delivery_health(request: Request, current: CurrentUser = Depends(require_admin)) -> dict:
    """Is anybody being told (docs/alerting.md): when delivery last worked or since when it fails, and how many alerts
    wait, need manual resolution, expired or were acknowledged. Counts and times only."""
    admin_service(request)  # 503 without a database
    return await alerts.Alerts(request.app.state.db.connection).health()


@router.get("/email-deliveries")
async def list_email_deliveries(request: Request, state: Literal["waiting", "sending", "sent", "superseded", "failed",
                                                                 "expired", "unknown"] | None = None,
                                limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=100_000),
                                current: CurrentUser = Depends(require_admin)) -> dict:
    """The stored activation and Partner application emails (migration 0112), newest first; optionally one state.
    `attention` counts failed (refused), expired (never accepted in 7 days) and unknown (may have arrived). Ids, the
    creator's slug, codes and times: never an address or a text."""
    admin_service(request)  # 503 without a database
    return await email_delivery.admin_view(request.app.state.db.connection, state=state, limit=limit, offset=offset)


@router.get("/onboarding")
async def onboarding_progress(request: Request, status: Literal["pending", "active"] | None = None,
                              blocked_by: str | None = None, limit: int = Query(50, ge=1, le=200),
                              offset: int = Query(0, ge=0, le=100_000),
                              current: CurrentUser = Depends(require_admin)) -> dict:
    """Onboarding progress (Stage 5 Phase A, read-only): every creator's checklist (app.onboarding.checklist), its
    application id and invitation delivery; optionally one status and/or only creators a condition blocks. Ids and
    slugs only: never the applicant's name, email or phone."""
    if blocked_by is not None and blocked_by not in checklist.CONDITIONS:
        raise AuthError(400, "blocked_by must be one of: " + ", ".join(checklist.CONDITIONS), "bad_condition")
    admin = admin_service(request)  # 503 without a database
    kyc = getattr(request.app.state, "kyc", None)
    return await checklist.admin_progress(
        request.app.state.db.connection, status=status, condition=blocked_by, limit=limit, offset=offset,
        environment=kyc.environment if kyc else None, accounts=admin.payment_accounts)


@router.get("/onboarding/auto-activation")
async def onboarding_auto_activation(request: Request, limit: int = Query(50, ge=1, le=200),
                                     offset: int = Query(0, ge=0, le=100_000),
                                     current: CurrentUser = Depends(require_admin)) -> dict:
    """Automatic activation (Stage 5 Phase B, migration 0042, read-only): the operator switch (enabled, when, by
    which operator, under which approval reference; only the operator changes it) and every automatic activation,
    newest first (creator id, slug, current status, time, PAN status, whether a payout hold covered it)."""
    admin_service(request)  # 503 without a database
    return await auto_activate.admin_view(request.app.state.db.connection, limit=limit, offset=offset)


class AuditEvent(BaseModel):
    """The fixed field list of the audit log: an extra column fails the request instead of reaching the answer."""
    model_config = ConfigDict(extra="forbid")
    created_at: datetime
    area: Literal[audit_log.AREAS]
    action: str
    actor_type: Literal["account", "agency", "moderator", "operator", "automatic", "unknown"]
    actor_id: UUID | None
    subject_type: str
    subject_id: UUID | None
    from_status: str | None
    to_status: str | None
    has_note: bool
    proof: Literal["passkey", "session"] | None  # how `actor_id` was established; None: not recorded, or no account


class AuditPage(BaseModel):
    total: int
    limit: int
    offset: int
    date_from: datetime
    date_to: datetime
    accounts_since: datetime
    events: list[AuditEvent]


AUDIT_DEFAULT, AUDIT_LONGEST = timedelta(days=30), timedelta(days=366)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


@router.get("/audit", response_model=AuditPage)
async def audit(request: Request, area: Literal[audit_log.AREAS] | None = None,
                action: str | None = Query(None, pattern=r"^[a-z_]{1,64}$"), actor_id: UUID | None = None,
                subject_id: UUID | None = None, date_from: datetime | None = None, date_to: datetime | None = None,
                limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=100_000),
                current: CurrentUser = Depends(require_admin)) -> AuditPage:
    """Recorded changes, newest first (docs/admin-audit-log.md): from `date_from` up to, not including, `date_to`
    (naive dates are UTC). Default: the last 30 days; at most a year. `subject_id` is a creator, account, application,
    affiliation, invoice or agency id (an agency: everything recorded under it). No text search, and notes are never
    returned, only whether one exists. `accounts_since`: earlier account changes were not recorded."""
    admin_service(request)  # 503 without a database
    until = _utc(date_to) if date_to else datetime.now(UTC)
    try:
        since = _utc(date_from) if date_from else until - AUDIT_DEFAULT
        valid = timedelta(0) < until - since <= AUDIT_LONGEST
    except OverflowError:  # a date at the edge of the calendar
        valid = False
    if not valid:
        raise AuthError(400, "The date range must be positive and at most a year", "bad_range")
    rows, total = await audit_log.search(
        request.app.state.db.connection, since=since, until=until, area=area, action=action,
        actor=str(actor_id) if actor_id else None, subject=str(subject_id) if subject_id else None,
        limit=limit, offset=offset)
    return AuditPage(total=total, limit=limit, offset=offset, date_from=since, date_to=until,
                     accounts_since=await audit_log.accounts_since(request.app.state.db.connection),
                     events=[AuditEvent(**r) for r in rows])
