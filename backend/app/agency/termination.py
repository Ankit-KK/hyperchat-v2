"""Termination requests (Partner Program 11.16, migration 0120; PDP v2.0 section 3.4).

Either side of one partnership may ask to end it: the agency's owner (through the partner portal, naming the partnership
by the invitation that created it) or the creator's owner (through the creator dashboard). An administrator approves or
refuses with a note and a passkey. A request alone changes nothing; an approval is 0070's termination (cause
agency_request or creator_request) in the same transaction, so the time is the moment of approval. The database owns
every rule (migration 0120; one open request per partnership AND side, so a side never learns whether the other asked); this module validates the request and shapes the answers. The other side never sees a
request or its reason, and a requester never sees the administrator's note.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

from app.agency.applications import no_control, text_lines
from app.auth.service import AuthError

# (HTTP status, message, code) for each refusal a definer can answer.
REFUSALS = {
    "not_authorized": (403, "This account cannot ask to end a partnership", "not_authorized"),
    "not_full": (403, "This agency's portal access does not allow this", "agency_restricted"),
    "not_found": (404, "No such partnership or request", "not_found"),
    "not_requestable": (409, "This partnership has already ended or was refused", "not_requestable"),
    "already_open": (409, "A request to end this partnership is already open", "already_open"),
    "not_open": (409, "This request is no longer open", "not_open"),
    "bad_request": (400, "The request is not valid", "bad_request"),
    "reason_required": (400, "A note of 1 to 500 characters is required", "reason_required"),
}
STATES = ("open", "withdrawn", "approved", "refused", "closed")
REQUEST_LIMIT = ("agency:termination-request", 20, 24 * 3600)  # per agency per day, refused attempts included


class RequestIn(BaseModel):
    """The optional reason the requester gives (kept for administrators; never shown to the other side)."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: StrictStr | None = Field(None, max_length=500)

    @field_validator("reason")
    @classmethod
    def _text(cls, value: str | None) -> str | None:
        return text_lines(value) if value else None  # blank means none


class DecisionIn(BaseModel):
    """An administrator's note, required for an approval and a refusal alike."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    note: StrictStr = Field(min_length=1, max_length=500)

    @field_validator("note")
    @classmethod
    def _text(cls, value: str) -> str:
        return no_control(value)


def refusal(result: str) -> AuthError:
    status, message, code = REFUSALS.get(result, REFUSALS["bad_request"])
    return AuthError(status, message, code, code=code)  # the portal reads agency_restricted


def iso(row: dict[str, Any]) -> dict[str, Any]:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in row.items()}


# What a requester sees of its OWN request: the state, its own reason and the dates. Never the note, the administrator
# or the other side.
OWN_COLUMNS = "t.id::text AS id, t.state, t.reason, t.created_at, t.closed_at"
# What an administrator sees.
ADMIN_SQL = """
    SELECT t.id::text AS id, t.affiliation_id::text AS affiliation_id, t.side, t.state, t.reason, t.created_at,
           t.closed_at, t.closed_by_user_id::text AS decided_by, t.decision_note,
           g.id::text AS agency_id, g.name AS agency_name, f.state AS affiliation_state, f.terminated_at,
           s.name AS applicant_name
    FROM public.agency_termination_requests t JOIN public.agency_affiliations f ON f.id = t.affiliation_id
    JOIN public.agencies g ON g.id = f.agency_id JOIN public.user_signups s ON s.id = f.signup_id
"""
