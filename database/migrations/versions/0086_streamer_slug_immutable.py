"""E8: a creator's slug never changes (12-06 backend audit, sections 4.6 and 6.1 B; queue number 0086).

Revision ID: 0086
Revises: 0077 (temporary: main's head when this was written; set to the previous queue head at merge)

Why: object ownership is checked against the creator's slug (app.soundboard.playback, app.obs.media and
app.storage.r2: soundboards/<slug>/..., voice-messages/<slug>_...), and selling a creator's own audio (#267, B1)
relies on that own-slug check. The foreign keys from streamer_soundboard_slots, soundboard_swap_log and api_keys are
ON UPDATE CASCADE (0003), so a slug UPDATE used to move every child row with it and orphan the creator's stored
objects; re-pointing one child row at another slug would hand it to another creator.

Decision: no owner decision provides a slug change path (OWNER-DECISIONS T19-2, 2026-12-03: display-name changes "must
not affect the creator's slug or URL"), so the slug never changes, for every role, with no bypass. A future change
path needs an owner decision and its own migration.

* public.streamer_slug_immutable(): a plain (SECURITY INVOKER) trigger function; EXECUTE for nobody (triggers do not
  need it). It refuses any UPDATE that changes streamer_slug (insufficient_privilege), leaves the row otherwise.
* Triggers BEFORE UPDATE OF streamer_slug, FOR EACH ROW, on streamers and on every table that stores the slug:
  streamer_soundboard_slots, soundboard_swap_log, soundboard_tnc_acceptances and api_keys. The foreign keys are kept:
  their cascade can no longer fire.
* INSERT and DELETE are untouched (creation, the cutover ETL and restores insert; deleting a creator still cascades).

No PAY-15 table, trigger or function is touched (no_payment_delta). Downgrade drops the triggers and the function.
"""

from alembic import op

revision = "0086"
down_revision = "0077"
branch_labels = None
depends_on = None

TABLES = ("streamers", "streamer_soundboard_slots", "soundboard_swap_log", "soundboard_tnc_acceptances", "api_keys")


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION public.streamer_slug_immutable() RETURNS trigger LANGUAGE plpgsql
        SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NEW.streamer_slug IS DISTINCT FROM OLD.streamer_slug THEN
                RAISE EXCEPTION 'a creator''s slug never changes (% on %): object ownership is keyed by it',
                    OLD.streamer_slug, TG_TABLE_NAME USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("REVOKE ALL ON FUNCTION public.streamer_slug_immutable() FROM PUBLIC")
    for t in TABLES:
        op.execute(f"CREATE TRIGGER {t}_slug_immutable BEFORE UPDATE OF streamer_slug ON public.{t} "
                   "FOR EACH ROW EXECUTE FUNCTION public.streamer_slug_immutable()")


def downgrade() -> None:
    for t in reversed(TABLES):
        op.execute(f"DROP TRIGGER {t}_slug_immutable ON public.{t}")
    op.execute("DROP FUNCTION public.streamer_slug_immutable()")
