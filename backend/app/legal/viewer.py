"""Viewer Interaction Terms at checkout (L-C, migration 0092): what the donor page shows and confirms.

GET /api/v1/public/legal/viewer-terms tells the checkout page whether confirmation is required, the current version, its
hash and the website page (V2 carries no copy of the text), and, separately, the Privacy Policy page: a notice link,
never part of the confirmation. Checkout sends back the version and hash the donor confirmed; the database
(donation_intents_viewer_terms_guard) refuses any other and records the registry row and the server's time with the
donation intent. Read-only here; nothing in this module writes.
"""

from datetime import datetime

from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field, StrictStr
from typing import Annotated

# One row: the switch (no change recorded = off) and the newest effective version of each document named.
CURRENT_SQL = """
    SELECT COALESCE((SELECT s.required FROM public.legal_viewer_terms_switch s ORDER BY s.id DESC LIMIT 1), false)
               AS required,
           v.version AS viewer_version, v.sha256 AS viewer_sha256, v.public_path AS viewer_path,
           v.effective_at AS viewer_effective_at, p.version AS privacy_version, p.public_path AS privacy_path
    FROM (SELECT 1) AS one
    LEFT JOIN LATERAL (SELECT d.version, d.sha256, d.public_path, d.effective_at FROM public.legal_documents d
                       WHERE d.document_key = 'viewer_terms' AND d.effective_at <= now()
                       ORDER BY d.effective_at DESC LIMIT 1) v ON true
    LEFT JOIN LATERAL (SELECT d.version, d.public_path FROM public.legal_documents d
                       WHERE d.document_key = 'privacy_policy' AND d.effective_at <= now()
                       ORDER BY d.effective_at DESC LIMIT 1) p ON true
"""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ViewerTermsDocument(_Model):
    version: str
    sha256: str
    public_path: str  # the page on the official website
    effective_at: datetime


class PrivacyNotice(_Model):
    version: str
    public_path: str


class ViewerTermsStatus(_Model):
    required: bool  # checkout refuses a donation without the confirmation
    viewer_terms: ViewerTermsDocument | None  # None: no version is effective (checkout then needs none)
    privacy_policy: PrivacyNotice | None  # a separate notice link, never confirmed with the terms


class ViewerTermsConfirmation(_Model):
    """Checkout body field: exactly the version and hash the donor was shown and confirmed."""
    version: Annotated[StrictStr, Field(min_length=1, max_length=40)]
    sha256: Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]


async def current(connection_factory) -> dict:
    async with connection_factory() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(CURRENT_SQL)
        return await cur.fetchone()


def status(row: dict) -> ViewerTermsStatus:
    viewer = None if row["viewer_version"] is None else ViewerTermsDocument(
        version=row["viewer_version"], sha256=row["viewer_sha256"], public_path=row["viewer_path"],
        effective_at=row["viewer_effective_at"])
    privacy = None if row["privacy_version"] is None else PrivacyNotice(version=row["privacy_version"],
                                                                         public_path=row["privacy_path"])
    return ViewerTermsStatus(required=row["required"], viewer_terms=viewer, privacy_policy=privacy)
