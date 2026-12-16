"""Creator signup interest (legacy SignupDialog, which inserted into public.user_signups directly).

Field rules are the legacy table policy (Supabase migration 20260120004900): name 1-100, email 5-255 and the
same pattern, mobile 8-20 of digits / + - ( ) / spaces, YouTube <= 500, Instagram <= 100. Values are trimmed;
the email is lowercased. Migration 0078 (CR-07): an agency invitation link may come with the application, together with
the creator agreement the applicant accepted; it is recorded with the unconfirmed application and redeemed only when
the email is confirmed. Migration 0051: a new application stays unconfirmed (hidden from admins and the auto-invite
loop) until its email is confirmed through the single-use, 1-hour link the form sends; unconfirmed ones are purged
after 7 days (app.maintenance).
"""

import re

from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

EMAIL = r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$"
MOBILE = r"^[0-9+\-\s()]+$"
INVITE = r"^[0-9a-f]{64}$"  # new_hex_token(32); a Field pattern (pydantic-core regex: $ is the end of the text)
FIELDS = ("name", "email", "mobile_number", "youtube_channel", "instagram_handle")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class SignupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100)
    email: str = Field(min_length=5, max_length=255, pattern=EMAIL)
    mobile_number: str = Field(min_length=8, max_length=20, pattern=MOBILE)
    youtube_channel: str | None = Field(None, max_length=500)
    instagram_handle: str | None = Field(None, max_length=100)
    # CR-07: all four or none (the form opened from an agency link)
    agency_invite: str | None = Field(None, pattern=INVITE)
    agreement_version: str | None = Field(None, max_length=64)
    agreement_sha256: str | None = Field(None, max_length=64)
    accept_agreement: bool | None = None

    @model_validator(mode="after")
    def _agency_fields_together(self):
        agency = (self.agency_invite, self.agreement_version, self.agreement_sha256, self.accept_agreement)
        if any(v is not None for v in agency) and not all(v is not None for v in agency):
            raise ValueError("an agency invitation needs the agreement version, its SHA-256 and accept_agreement")
        return self

    @field_validator("name", "youtube_channel", "instagram_handle")
    @classmethod
    def _no_control_characters(cls, value: str | None) -> str | None:
        if value is not None and _CONTROL.search(value):
            raise ValueError("must not contain control characters")
        return value or None  # an empty optional field is stored as NULL, as legacy did

    @field_validator("email")
    @classmethod
    def _lowercase(cls, value: str) -> str:
        return value.lower()


class SignupRepository:
    def __init__(self, connection_factory) -> None:
        self._conn = connection_factory

    async def add(self, signup: SignupRequest) -> str | None:
        """Store an application as UNCONFIRMED (migration 0051) and return its id, which still needs its email
        confirmed; a repeat of an unconfirmed one returns the same id (a new link; the first submission's fields are
        kept, as before). None when the email already has a confirmed application (in any letter case): nothing
        changes, and the caller answers the same."""
        # shortcut: lower(email) scans the table (232 rows on DEV); add an index on lower(email) if it grows large
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("""
                INSERT INTO public.user_signups (name, email, mobile_number, youtube_channel, instagram_handle,
                                                 email_confirmed_at)
                SELECT %(name)s, %(email)s, %(mobile_number)s, %(youtube_channel)s, %(instagram_handle)s, NULL
                WHERE NOT EXISTS (SELECT 1 FROM public.user_signups WHERE lower(email) = %(email)s)
                ON CONFLICT (email) DO NOTHING
                RETURNING id::text
            """, signup.model_dump(include=set(FIELDS)))
            if row := await cur.fetchone():
                return row["id"]
            await cur.execute("SELECT id::text FROM public.user_signups WHERE lower(email) = %(email)s "
                              "AND email_confirmed_at IS NULL", {"email": signup.email})
            row = await cur.fetchone()
            return row["id"] if row else None

    async def set_agency_context(self, signup_id: str, token_hash: str, version: str, sha256: str) -> str:
        """Record the invitation and accepted agreement with an unconfirmed application (0078): 'set', or 'kept' when
        it already has one (the first agency-linked submission wins), or 'not_unconfirmed'."""
        async with self._conn() as conn, conn.cursor() as cur:
            await cur.execute("SELECT public.agency_signup_context_set(%s, %s, %s, %s)",
                              (signup_id, token_hash, version, sha256))
            return (await cur.fetchone())[0]

    async def invitation_agency(self, token_hash: str, email: str | None = None) -> str | None:
        """The inviting agency's name for an open link (bound to `email` when given), else None."""
        async with self._conn() as conn, conn.cursor() as cur:
            await cur.execute("SELECT public.agency_invitation_agency(%s, %s)", (token_hash, email))
            return (await cur.fetchone())[0]

    async def unconfirmed_id(self, email: str) -> str | None:
        async with self._conn() as conn, conn.cursor() as cur:
            await cur.execute("SELECT id::text FROM public.user_signups WHERE lower(email) = lower(%s) "
                              "AND email_confirmed_at IS NULL", (email,))
            row = await cur.fetchone()
            return row[0] if row else None

    async def create_confirm_token(self, signup_id: str, token_hash: str,
                                   ttl_minutes: int) -> tuple[str, str | None] | None:
        """A new confirmation link for a still unconfirmed application, burning every older open one; returns the
        application's email and the agency its email must name (0078: the database records on the link what it named,
        in this transaction), or None (nothing written) when it is confirmed or gone."""
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT email FROM public.user_signups WHERE id = %s AND email_confirmed_at IS NULL "
                              "FOR UPDATE", (signup_id,))
            row = await cur.fetchone()
            if row is None:
                return None
            await cur.execute("UPDATE public.signup_confirm_tokens SET used_at = now() WHERE signup_id = %s "
                              "AND used_at IS NULL", (signup_id,))
            await cur.execute("INSERT INTO public.signup_confirm_tokens (signup_id, token_hash, expires_at) "
                              "VALUES (%s, %s, now() + make_interval(mins => %s)) RETURNING agency_invite_hash IS NOT NULL",
                              (signup_id, token_hash, ttl_minutes))
            named = (await cur.fetchone())[0]
            agency = None
            if named:  # the link accepts the invitation, so its email names the agency (else a plain email)
                await cur.execute("SELECT public.agency_signup_context_agency(%s)", (signup_id,))
                agency = (await cur.fetchone())[0]
                if agency is None:  # never a named link with a plain email: roll back, no link and no email
                    raise RuntimeError("confirmation link names an agency invitation without an agency name")
            return row[0], agency

    async def confirm(self, token_hash: str) -> tuple[str, str | None, str | None, str | None]:
        """(outcome, id, agency redemption, email): ('confirmed', id, redemption, email), ('expired', id, None, None)
        for a link that ran out, or ('invalid', None, None, None). Under the application's row lock: single use, and
        confirming burns every other open link. In the same transaction a recorded agency invitation is redeemed when
        the clicked link's email named it (0078: agency_signup_redeem; 'none' without one, 'not_named' for a plain
        link); an exact match rejects the application there (OD-P2)."""
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT signup_id::text FROM public.signup_confirm_tokens WHERE token_hash = %s",
                              (token_hash,))
            found = await cur.fetchone()
            if found is None:
                return "invalid", None, None, None
            signup_id = found[0]
            await cur.execute("SELECT email_confirmed_at IS NULL FROM public.user_signups WHERE id = %s FOR UPDATE",
                              (signup_id,))
            pending = await cur.fetchone()
            await cur.execute("SELECT used_at IS NULL, expires_at > now() FROM public.signup_confirm_tokens "
                              "WHERE token_hash = %s FOR UPDATE", (token_hash,))
            unused, fresh = await cur.fetchone()
            if pending is None or not pending[0] or not unused:
                return "invalid", None, None, None
            if not fresh:
                return "expired", signup_id, None, None
            await cur.execute("UPDATE public.user_signups SET email_confirmed_at = now() WHERE id = %s "
                              "RETURNING email", (signup_id,))
            email = (await cur.fetchone())[0]
            await cur.execute("UPDATE public.signup_confirm_tokens SET used_at = now() WHERE signup_id = %s "
                              "AND used_at IS NULL", (signup_id,))
            await cur.execute("SELECT public.agency_signup_redeem(%s, %s)", (signup_id, token_hash))
            return "confirmed", signup_id, (await cur.fetchone())[0], email
