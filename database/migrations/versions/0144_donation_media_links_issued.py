"""Which media links were issued to whom, for the approval of donations with media (owner decisions 2026-12-23).

Revision ID: 0144
Revises: 0121

Step 1 of the design (record only): nothing is refused because of these records.

* donation_media_links_issued: one row per link that a signed-in person was given to one file of one donation. A row
  proves that the server issued the link to that account in that session, for the file with that fingerprint. It does
  not prove that the link was used or that anyone watched or listened. The stored address and the file's name, size and
  ETag are kept only as SHA-256 values; the link itself is never stored. Append-only for every role. No foreign keys:
  the row outlives the donation, the session and the account.
* moderation_actions.media_evidence: what an approval found for each file (app.dashboard.media_review). NULL: nobody
  evaluated it (every earlier row and every other action); '{}': the donation had nothing to open.

The downgrade refuses while a link or an approval's evidence is recorded.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0144"
down_revision = "0121"
branch_labels = None
depends_on = None


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:12]}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_ROLES = _load(pathlib.Path(__file__).parent.parent / "runtime_roles.py")  # the one role register (L-R1)
EVERYONE = _ROLES.everyone()
APPEND_ONLY = "donation_media_links_issued_append_only"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("""
        CREATE TABLE public.donation_media_links_issued (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            donation_id uuid NOT NULL,
            streamer_id uuid NOT NULL,
            kind text NOT NULL CHECK (kind IN ('voice', 'picture', 'hypersound', 'ai_audio')),
            url_sha256 text NOT NULL CHECK (url_sha256 ~ '^[0-9a-f]{64}$'),
            fingerprint text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
            user_id uuid NOT NULL,
            session_id uuid NOT NULL,
            issued_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("CREATE INDEX donation_media_links_issued_donation_idx ON public.donation_media_links_issued "
               "(donation_id, issued_at)")
    op.execute(f"""
        CREATE FUNCTION public.{APPEND_ONLY}() RETURNS trigger LANGUAGE plpgsql
        SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            RAISE EXCEPTION 'public.% is append-only (% refused)', TG_TABLE_NAME, TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END $$
    """)
    op.execute(f"REVOKE ALL ON FUNCTION public.{APPEND_ONLY}() FROM {EVERYONE}")
    op.execute(f"CREATE TRIGGER {APPEND_ONLY} BEFORE UPDATE OR DELETE ON public.donation_media_links_issued "
               f"FOR EACH ROW EXECUTE FUNCTION public.{APPEND_ONLY}()")
    op.execute(f"CREATE TRIGGER {APPEND_ONLY}_truncate BEFORE TRUNCATE ON public.donation_media_links_issued "
               f"FOR EACH STATEMENT EXECUTE FUNCTION public.{APPEND_ONLY}()")
    op.execute(f"REVOKE ALL ON public.donation_media_links_issued FROM {EVERYONE}")
    op.execute("GRANT SELECT, INSERT ON public.donation_media_links_issued TO hyperchat_app")
    op.execute("GRANT SELECT ON public.donation_media_links_issued TO hyperchat_readonly")
    op.execute("ALTER TABLE public.moderation_actions ADD COLUMN media_evidence jsonb "
               "CONSTRAINT moderation_actions_media_evidence_object CHECK (jsonb_typeof(media_evidence) = 'object')")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM public.donation_media_links_issued)
               OR EXISTS (SELECT 1 FROM public.moderation_actions WHERE media_evidence IS NOT NULL) THEN
                RAISE EXCEPTION 'downgrade of 0144 stopped: records of issued media links would be lost (nothing was changed)';
            END IF;
        END $$
    """)
    op.execute("ALTER TABLE public.moderation_actions DROP COLUMN media_evidence")
    op.execute("DROP TABLE public.donation_media_links_issued")
    op.execute(f"DROP FUNCTION public.{APPEND_ONLY}()")
