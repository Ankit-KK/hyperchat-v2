"""The signed-in account's legal status, its records, and the gate (migration 0091).

GET /api/v1/me/terms reads public.legal_status; POST /api/v1/me/terms/accept and /acknowledge call public.legal_record,
which takes the version, hash and time from the registry and the server, and refuses a version or hash that is not the
current one, or a session that is not live. require_legal_acceptance is the one check the creator routes share
(app.authz.dependencies.require_streamer_access and the realtime dashboard channel): an administrator acting as
administrator passes; any other account needs a valid record of every creator document, else 403
legal_acceptance_required with the outstanding documents. A registry that cannot be read, or holds no creator kind,
refuses (503): it never lets everyone in.
"""

import logging

import psycopg
from fastapi import Request
from psycopg.rows import dict_row

from app.auth.dependencies import CurrentUser
from app.auth.repository import User
from app.auth.service import AuthError
from app.dashboard.models import LegalDocument, TermsStatus
from app.security.audit import security_event

log = logging.getLogger(__name__)

CREATOR = "creator"
USER_AGENT_MAX = 512
_REFUSALS = {  # legal_record's refusal codes -> (status, message, API code)
    "unknown_document": (404, "Unknown legal document", "legal_document_unknown"),
    "wrong_action": (409, "This document is not recorded with this action", "legal_wrong_action"),
    "not_published": (409, "This document has no published version yet", "legal_not_published"),
    "version_mismatch": (409, "This is not the current version of the document", "legal_version_mismatch"),
    "no_session": (401, "Not signed in", "no_session"),
}


class LegalAcceptanceRequired(AuthError):
    """403 with the documents the account still has to accept or acknowledge."""

    def __init__(self, outstanding: list[dict]) -> None:
        super().__init__(403, "Please review the current legal documents first", "legal_acceptance_required",
                         code="legal_acceptance_required")
        self.outstanding = outstanding

    def body(self) -> dict:
        return {**super().body(), "outstanding": self.outstanding}


def unavailable() -> AuthError:
    return AuthError(503, "Legal documents are unavailable right now. Please try again later.",
                     "legal_registry_unavailable", code="legal_registry_unavailable")


class LegalRepository:
    def __init__(self, connection_factory) -> None:
        self._conn = connection_factory

    async def status(self, user_id: str, audience: str = CREATOR) -> list[dict]:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT * FROM public.legal_status(%s, %s)", (user_id, audience))
            return await cur.fetchall()

    async def record(self, user_id: str, session_id: str, key: str, version: str, sha256: str, action: str,
                     user_agent: str | None) -> str:
        async with self._conn() as conn, conn.cursor() as cur:
            await cur.execute("SELECT public.legal_record(%s, %s, %s, %s, %s, %s, %s)",
                              (user_id, session_id, key, version, sha256, action, user_agent))
            return (await cur.fetchone())[0]


def _repo(request: Request) -> LegalRepository:
    repo = getattr(request.app.state, "legal", None)
    if repo is None:
        raise unavailable()
    return repo


async def _rows(request: Request, user: User) -> list[dict]:
    try:
        rows = await _repo(request).status(user.id)
    except psycopg.Error as exc:
        log.error("legal status unreadable", extra={"error": type(exc).__name__})
        raise unavailable() from None
    if not rows:  # no creator kind at all: fail closed
        raise unavailable()
    return rows


def _documents(rows: list[dict]) -> list[LegalDocument]:
    return [LegalDocument(**row) for row in rows]


async def require_legal_acceptance(request: Request, user: User) -> None:
    if user.role == "admin":  # an administrator acting as administrator is never asked (rule 6)
        return
    outstanding = [d for d in _documents(await _rows(request, user)) if not d.satisfied]
    if outstanding:
        raise LegalAcceptanceRequired([d.model_dump(mode="json") for d in outstanding])


async def status(request: Request, user: User) -> TermsStatus:
    documents = _documents(await _rows(request, user))
    is_admin = user.role == "admin"
    return TermsStatus(is_admin=is_admin, complete=is_admin or all(d.satisfied for d in documents),
                       documents=documents)


async def record(request: Request, current: CurrentUser, key: str, version: str, sha256: str, action: str,
                 user_agent: str | None) -> TermsStatus:
    try:
        result = await _repo(request).record(current.user.id, current.session.id, key, version, sha256, action,
                                             (user_agent or "")[:USER_AGENT_MAX] or None)
    except psycopg.Error as exc:
        log.error("legal record failed", extra={"error": type(exc).__name__})
        raise unavailable() from None
    if result in _REFUSALS:
        code, message, reason = _REFUSALS[result]
        raise AuthError(code, message, reason, code=reason)
    if result == "ok":
        security_event("legal_" + action, level=logging.INFO, user_id=current.user.id, reason=f"{key}:{version}")
    return await status(request, current.user)
