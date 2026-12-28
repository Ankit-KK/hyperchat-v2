"""Agency applications (Partner Program G01): the public form and admin review.

  submitted --approve (step-up agency.application.approve)--> approved (one active agency created)
            --reject--> rejected        (the applicant may apply again: a new application; history is kept)

The review columns and the agency are written only by the database definers agency_application_approve and
agency_application_reject (migration 0062); hyperchat_app may insert an application's own fields and
read. Approval grants no payout, rate or invoice right.

The program opens only when the operator configures the current terms (HYPERCHAT_AGENCY_TERMS_VERSION and
HYPERCHAT_AGENCY_TERMS_SHA256): the applicant must accept exactly that version and text, recorded with the application.
Unset, the form answers 503.
"""

import re
import uuid
from datetime import UTC, datetime
from typing import Literal

from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, field_validator

from app.auth.repository import User
from app.auth.service import AuthError
from app.auth.tokens import email_throttle_key, sha256_hex, sign_payload, verify_payload
from app.public.signups import EMAIL
from app.security.audit import security_event
from app.stepup.grants import Grant, consume

STATUSES = ("submitted", "approved", "rejected")
ORG_TYPES = ("agency", "esports_organization", "talent_manager", "creator_network", "other")
NOTICE_RATE = ("agency-application:email", 3, 3600)  # form-triggered emails per address and hour
# What the applicant is told. Never the rejection reason (an internal note), the organisation's name (anyone can type
# one on the public form) or whether another application or agency exists.
NOTICES = {
    "submitted": "We have received your application to the HyperChat Partner Program. It is waiting for review, and we "
                 "will email you when there is a decision.",
    "approved": "Your application to the HyperChat Partner Program was approved. Opening your partner portal account "
                "is a separate step: we will contact you about it.",
    "rejected": "We reviewed your application to the HyperChat Partner Program and can't accept it. You may apply "
                "again.",
}
STATUS_PURPOSE = "agency-application-status"  # signed into the link: no other signed value opens a status
STATUS_LINK_SECONDS = 30 * 24 * 3600
# A link carries its email's own time. It works until a newer email about the same application was accepted for
# sending ('sent' is final, 0112), and only from the delivery's start on: email_delivery_restart(), the owner's step
# after a restore, moves that start and so ends every link issued before (docs/backup-recovery.md).
STATUS_SQL = """
SELECT a.review_status AS status, a.created_at AS applied_at, a.reviewed_at AS decided_at
FROM public.agency_applications a, public.email_delivery_state s
WHERE a.id = %(id)s AND %(as_of)s::timestamptz >= s.start_at AND NOT EXISTS (
    SELECT 1 FROM public.email_deliveries d
    WHERE d.subject_id = a.id AND d.state = 'sent' AND d.as_of > %(as_of)s::timestamptz)
"""
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_HTTPS = re.compile(r"^https://[^\s]+\Z")
_COLS = """a.id::text, a.organization_name, a.organization_type, a.country_code, a.representative_name,
    a.contact_email, a.website, a.social_links, a.description, a.terms_version, a.terms_sha256, a.terms_accepted_at,
    a.created_at, a.review_status, a.reviewed_by::text, a.reviewed_at, a.rejection_reason, a.agency_id::text"""
_REFUSALS = {
    "not_found": (404, "Application not found"),
    "already_approved": (409, "This application is already approved"),
    "not_reviewable": (409, "Only a submitted application can be approved or rejected"),
    "not_authorized": (403, "Only an active administrator can review applications"),
    "reason_required": (400, "reason is required (at most 500 characters)"),
}


def no_control(value: str) -> str:
    """A single-line text: no control characters."""
    if _CONTROL.search(value):
        raise ValueError("must not contain control characters")
    return value


def https_link(value: str | None) -> str | None:
    """One website: https only, or None. The application and the agency profile (11.14) share this rule."""
    if value and not _HTTPS.match(value):
        raise ValueError("must be an https:// link")
    return value or None


def https_links(value: list[str]) -> list[str]:
    """Social links: blanks dropped, each an https link of at most 300 characters (the count is the field's limit)."""
    links = [v.strip() for v in value if v.strip()]
    if any(len(v) > 300 or not _HTTPS.match(v) for v in links):
        raise ValueError("each link must be an https:// link of at most 300 characters")
    return links


def text_lines(value: str) -> str:
    """A description: line breaks allowed, no other control characters."""
    if _CONTROL.search(value.replace("\r\n", "\n").replace("\n", "")):
        raise ValueError("must not contain control characters")
    return value


def status_token(secret: str, application_id: str, as_of: datetime) -> str:
    """The emailed proof for one application's status page (11.17), valid at most 30 days from the email's own time
    (STATUS_SQL): the same email renders the same link on every try. Signed, not stored, so nobody can end one link."""
    return sign_payload(secret, {"p": STATUS_PURPOSE, "a": application_id, "t": as_of.astimezone(UTC).isoformat()},
                        STATUS_LINK_SECONDS, now=as_of.timestamp())


class AgencyApplicationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    organization_name: StrictStr = Field(min_length=1, max_length=200)
    organization_type: Literal[ORG_TYPES]
    country_code: StrictStr = Field(pattern=r"^[A-Za-z]{2}$")
    representative_name: StrictStr = Field(min_length=1, max_length=200)
    contact_email: StrictStr = Field(min_length=5, max_length=254, pattern=EMAIL)
    website: StrictStr | None = Field(None, max_length=300)
    social_links: list[StrictStr] = Field(default_factory=list, max_length=5)
    description: StrictStr = Field(min_length=1, max_length=2000)
    terms_version: StrictStr = Field(max_length=64)
    terms_sha256: StrictStr = Field(max_length=64)
    accept_terms: StrictBool

    @field_validator("organization_name", "representative_name", "terms_version", "terms_sha256")
    @classmethod
    def _no_control_characters(cls, value: str) -> str:
        return no_control(value)

    @field_validator("description")
    @classmethod
    def _text_lines(cls, value: str) -> str:
        return text_lines(value)

    @field_validator("contact_email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.lower()

    @field_validator("country_code")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.upper()

    @field_validator("website")
    @classmethod
    def _https(cls, value: str | None) -> str | None:
        return https_link(value)

    @field_validator("social_links")
    @classmethod
    def _links(cls, value: list[str]) -> list[str]:
        return https_links(value)


class _Refused(Exception):
    """Rolls the approval transaction back with the definer's result code."""


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def public_application(row: dict) -> dict:
    return {**row, **{k: _iso(row[k]) for k in ("terms_accepted_at", "created_at", "reviewed_at")}}


class AgencyApplicationRepository:
    def __init__(self, connection_factory) -> None:
        self._conn = connection_factory

    async def add(self, body: AgencyApplicationRequest) -> str | None:
        """The new application's id, or None when the address already has an open or approved one (nothing stored;
        the caller answers the same either way)."""
        fields = body.model_dump(exclude={"accept_terms"})
        cols = ", ".join(fields)
        async with self._conn() as conn, conn.cursor() as cur:
            await cur.execute(f"INSERT INTO public.agency_applications ({cols}) "
                              f"VALUES ({', '.join('%(' + k + ')s' for k in fields)}) "
                              "ON CONFLICT DO NOTHING RETURNING id::text", fields)
            row = await cur.fetchone()
            return row[0] if row else None

    async def request_receipt(self, email: str) -> None:
        async with self._conn() as conn, conn.cursor() as cur:
            await cur.execute("SELECT public.email_delivery_request_receipt(%s)", (email,))

    async def status(self, application_id: str, as_of: str) -> dict | None:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(STATUS_SQL, {"id": application_id, "as_of": as_of})
            return await cur.fetchone()

    async def search(self, status: str | None, limit: int, offset: int) -> tuple[list[dict], int]:
        cond, params = ("a.review_status = %s", [status]) if status else ("true", [])
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"SELECT count(*) AS n FROM public.agency_applications a WHERE {cond}", params)
            total = (await cur.fetchone())["n"]
            await cur.execute(f"SELECT {_COLS} FROM public.agency_applications a WHERE {cond} "
                              "ORDER BY a.created_at DESC, a.id LIMIT %s OFFSET %s", [*params, limit, offset])
            return await cur.fetchall(), total

    async def get(self, application_id: str) -> tuple[dict | None, list[dict], dict | None]:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"SELECT {_COLS} FROM public.agency_applications a WHERE a.id = %s", (application_id,))
            row = await cur.fetchone()
            if row is None:
                return None, [], None
            await cur.execute("SELECT action, actor_user_id::text, note, agency_id::text, created_at "
                              "FROM public.agency_application_events WHERE application_id = %s "
                              "ORDER BY created_at, id", (application_id,))
            events = await cur.fetchall()
            agency = None
            if row["agency_id"]:
                await cur.execute("SELECT id::text, name, country_code, status, created_at FROM public.agencies "
                                  "WHERE id = %s", (row["agency_id"],))
                agency = await cur.fetchone()
            return row, events, agency

    async def approve(self, application_id: str, actor_id: str, grant: Grant | None) -> tuple[str, str | None]:
        """One transaction: the step-up grant is consumed, then the definer claims it at its anchor write."""
        try:
            async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                await consume(cur, grant)
                await cur.execute("SELECT o_result, o_agency_id::text "
                                  "FROM public.agency_application_approve(%s, %s)", (application_id, actor_id))
                row = await cur.fetchone()
                if row["o_result"] != "approved":
                    raise _Refused(row["o_result"])  # rolls back: a refused approval leaves the grant unspent
                return row["o_result"], row["o_agency_id"]
        except _Refused as refused:
            return str(refused), None

    async def reject(self, application_id: str, actor_id: str, reason: str) -> str:
        async with self._conn() as conn, conn.cursor() as cur:
            await cur.execute("SELECT public.agency_application_reject(%s, %s, %s)", (application_id, actor_id, reason))
            return (await cur.fetchone())[0]


class AgencyApplicationService:
    def __init__(self, repo: AgencyApplicationRepository) -> None:
        self.repo = repo

    @staticmethod
    def _id(application_id: str) -> str:
        try:
            return str(uuid.UUID(application_id))
        except (ValueError, AttributeError, TypeError):
            raise AuthError(404, "Application not found", "not_found") from None

    @staticmethod
    def _check(result: str, ok: str) -> None:
        if result != ok:
            status, message = _REFUSALS[result]
            raise AuthError(status, message, result)

    async def status(self, secret: str, token: str) -> dict | None:
        """What the holder of an emailed link may see: that application's status and its two dates. None for every link
        that does not open one, whatever the reason."""
        link = verify_payload(secret, token)
        if not link or link.get("p") != STATUS_PURPOSE or not link.get("t"):
            return None
        row = await self.repo.status(link["a"], link["t"])
        return {**row, "message": NOTICES[row["status"]]} if row else None

    async def search(self, *, status: str, limit: int, offset: int) -> dict:
        if status != "all" and status not in STATUSES:
            raise AuthError(400, "status must be one of: all, " + ", ".join(STATUSES), "bad_status")
        rows, total = await self.repo.search(None if status == "all" else status, limit, offset)
        return {"applications": [public_application(r) for r in rows], "total": total}

    async def get(self, application_id: str) -> dict:
        row, events, agency = await self.repo.get(self._id(application_id))
        if row is None:
            raise AuthError(404, "Application not found", "not_found")
        return {"application": public_application(row),
                "events": [{**e, "created_at": _iso(e["created_at"])} for e in events],
                "agency": {**agency, "created_at": _iso(agency["created_at"])} if agency else None}

    async def approval_params(self, application_id: str) -> dict:
        """The agency.application.approve step-up parameters, as the database recomputes them from the row."""
        row, _, _ = await self.repo.get(self._id(application_id))
        if row is None:
            raise AuthError(404, "Application not found", "not_found")
        return {"email": row["contact_email"], "organization_name": row["organization_name"]}

    async def approve(self, admin: User, application_id: str, ip: str | None, grant: Grant | None) -> dict:
        application_id = self._id(application_id)
        result, agency_id = await self.repo.approve(application_id, admin.id, grant)
        self._check(result, "approved")
        security_event("agency_application_reviewed", level=20, user_id=admin.id, reason="approve", client_ip=ip,
                       agency_id=agency_id)
        return await self.get(application_id)

    async def reject(self, admin: User, application_id: str, reason: str, ip: str | None) -> dict:
        application_id = self._id(application_id)
        self._check(await self.repo.reject(application_id, admin.id, reason), "rejected")
        security_event("agency_application_reviewed", level=20, user_id=admin.id, reason="reject", client_ip=ip)
        return await self.get(application_id)

    # ── emails to the applicant ──────────────────────────────────────────────────────────────────────────────
    async def request_receipt(self, email: str, ip: str | None, auth) -> None:
        """After every accepted form, and after the response: ask for an email with the status of the address's newest
        application, so a repeat gets its status and the caller of the form learns nothing. app.email_delivery sends
        it, and a decision's email by itself. Never raises: an email cannot change an answer."""
        try:
            if not await auth.repo.hit_rate_limit(f"email:{sha256_hex(email_throttle_key(email))}", *NOTICE_RATE):
                security_event("agency_application_notice_not_sent", reason="address_rate_limited", client_ip=ip)
                return
            await self.repo.request_receipt(email)
        except Exception as exc:  # noqa: BLE001 - background work: log and stop
            security_event("agency_application_notice_failed", level=40, reason=type(exc).__name__, client_ip=ip)
