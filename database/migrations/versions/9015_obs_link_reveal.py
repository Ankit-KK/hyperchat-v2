"""13.8 (owner decision Q-42, 2026-12-16): a creator can see and copy their own OBS link again.

Revision ID: 9015 (placeholder: the number is set when this PR's turn comes)
Revises: 0101  (temporary: 9015 is a placeholder; its number and parent are set when it merges)

* obs_tokens.token_sealed / token_key_id: the link's token, encrypted by the API (AES-256-GCM, app.obs.links) with a key
  that is never in the database or its backups. Authentication still uses token_hash alone. Both columns are NULL for
  every existing link: it keeps working and cannot be shown.
* obs_tokens_seal: a sealed value exists only while the link is active and not revoked (also not during the 60 second
  replacement period). The trigger clears it in the same UPDATE, whoever ends the link, so ending a link never fails.
* streamers_obs_links_owner_change: any change of streamers.user_id, by any role, ends every link of the creator at
  once, in the same transaction (is_active = false, revoked_at = now(); obs_tokens_seal then clears the sealed values):
  the previous owner's links stop working before the new owner has access, and the new owner makes new ones (Q-126
  R2). This replaces D13's "OBS tokens are kept on a transfer".
* obs_tokens.home: the database (cluster identity and database oid) in which the link was made. A link is accepted only
  there (app.security.pg_stores, app.realtime.payloads). pg_restore copies the value, so after a restore into a new
  database (docs/backup-recovery.md) no link from the backup is accepted: a restore never reactivates a revoked link
  (owner, 2026-12-16). The mark does not cover a set from BEFORE this revision that is restored and then migrated, a
  restore into the same database (--clean), or a copy of the whole server's disk: python -m app.backup.obs_links
  revokes every link after a restore and is required in every case.
* obs_link_reveals: who was shown which link, when. Append-only for every role.
* obs_link_restore_checks (Q-126 R3): one row per database (obs_link_home()) in which it was verified that no link
  made before the database came to be is usable. The upgrade writes the row of the database it runs in; after a
  restore into a new database there is none, and no link is shown (obs_link_restore_unverified) until
  python -m app.backup.obs_links has ended every link and counted none usable, which writes it. Append-only; only the
  schema owner writes it. Same limits as the mark above: a restore into the same database (--clean) or a disk copy
  keeps the row, so the restore step stays required in every case.

The downgrade refuses while a reveal is recorded; links keep working after it.
"""

import importlib.util
import pathlib

from alembic import op

revision = "9015"
down_revision = "0101"
branch_labels = None
depends_on = None


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:12]}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_ROLES = _load(pathlib.Path(__file__).parent.parent / "runtime_roles.py")  # the one role register (L-R1)
EVERYONE = _ROLES.everyone()
SEALED_BYTES = 12 + 68 + 16  # nonce, "obs_" + 64 hex, GCM tag (app.obs.links)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("""
        CREATE FUNCTION public.obs_link_home() RETURNS text LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
            SELECT (SELECT c.system_identifier FROM pg_catalog.pg_control_system() c)::text || '/'
                || (SELECT d.oid FROM pg_catalog.pg_database d WHERE d.datname = pg_catalog.current_database())::text
        $$
    """)
    op.execute(f"REVOKE ALL ON FUNCTION public.obs_link_home() FROM {EVERYONE}")
    op.execute("GRANT EXECUTE ON FUNCTION public.obs_link_home() TO hyperchat_app, hyperchat_worker")
    op.execute(f"""
        ALTER TABLE public.obs_tokens
            ADD COLUMN token_sealed bytea,
            ADD COLUMN token_key_id smallint,
            ADD COLUMN home text NOT NULL DEFAULT public.obs_link_home(),
            ADD CONSTRAINT obs_tokens_sealed_only_while_usable CHECK (
                (token_sealed IS NULL) = (token_key_id IS NULL)
                AND (token_sealed IS NULL OR (is_active IS TRUE AND revoked_at IS NULL
                                              AND octet_length(token_sealed) = {SEALED_BYTES})))
    """)
    op.execute("""
        CREATE FUNCTION public.obs_tokens_seal() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NEW.is_active IS NOT TRUE OR NEW.revoked_at IS NOT NULL THEN
                NEW.token_sealed := NULL;
                NEW.token_key_id := NULL;
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE FUNCTION public.streamers_obs_links_owner_change() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            UPDATE public.obs_tokens SET is_active = false,
                revoked_at = CASE WHEN revoked_at IS NOT NULL AND revoked_at <= now() THEN revoked_at ELSE now() END
            WHERE streamer_id = NEW.id AND (is_active IS TRUE OR revoked_at IS NULL OR revoked_at > now());
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TABLE public.obs_link_reveals (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            token_id uuid NOT NULL,  -- no foreign keys: the record outlives the link, the creator and the account
            streamer_id uuid NOT NULL,
            user_id uuid NOT NULL,
            revealed_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX obs_link_reveals_streamer_idx ON public.obs_link_reveals (streamer_id, revealed_at)")
    op.execute("""
        CREATE TABLE public.obs_link_restore_checks (
            home text PRIMARY KEY,
            checked_at timestamptz NOT NULL DEFAULT now(),
            revoked integer NOT NULL CHECK (revoked >= 0),
            still_usable integer NOT NULL CHECK (still_usable = 0)
        )
    """)
    # the database this upgrade runs in made every link it holds: nothing to verify here
    op.execute("INSERT INTO public.obs_link_restore_checks (home, revoked, still_usable) "
               "VALUES (public.obs_link_home(), 0, 0)")
    op.execute("""
        CREATE FUNCTION public.obs_link_reveals_append_only() RETURNS trigger LANGUAGE plpgsql
        SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            RAISE EXCEPTION 'public.% is append-only (% refused)', TG_TABLE_NAME, TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END $$
    """)
    for name in ("obs_tokens_seal", "streamers_obs_links_owner_change", "obs_link_reveals_append_only"):
        op.execute(f"REVOKE ALL ON FUNCTION public.{name}() FROM {EVERYONE}")
    op.execute("CREATE TRIGGER obs_tokens_seal BEFORE INSERT OR UPDATE ON public.obs_tokens FOR EACH ROW "
               "WHEN (NEW.token_sealed IS NOT NULL OR NEW.token_key_id IS NOT NULL) "
               "EXECUTE FUNCTION public.obs_tokens_seal()")
    op.execute("CREATE TRIGGER streamers_obs_links_owner_change AFTER UPDATE ON public.streamers FOR EACH ROW "
               "WHEN (OLD.user_id IS DISTINCT FROM NEW.user_id) "
               "EXECUTE FUNCTION public.streamers_obs_links_owner_change()")
    op.execute("CREATE TRIGGER obs_link_reveals_append_only BEFORE UPDATE OR DELETE ON public.obs_link_reveals "
               "FOR EACH ROW EXECUTE FUNCTION public.obs_link_reveals_append_only()")
    op.execute("CREATE TRIGGER obs_link_reveals_append_only_truncate BEFORE TRUNCATE ON public.obs_link_reveals "
               "FOR EACH STATEMENT EXECUTE FUNCTION public.obs_link_reveals_append_only()")
    op.execute("CREATE TRIGGER obs_link_restore_checks_append_only BEFORE UPDATE OR DELETE "
               "ON public.obs_link_restore_checks FOR EACH ROW EXECUTE FUNCTION public.obs_link_reveals_append_only()")
    op.execute("CREATE TRIGGER obs_link_restore_checks_append_only_truncate BEFORE TRUNCATE "
               "ON public.obs_link_restore_checks FOR EACH STATEMENT "
               "EXECUTE FUNCTION public.obs_link_reveals_append_only()")
    op.execute(f"REVOKE ALL ON public.obs_link_reveals FROM {EVERYONE}")
    op.execute(f"REVOKE ALL ON public.obs_link_restore_checks FROM {EVERYONE}")
    op.execute("GRANT SELECT ON public.obs_link_restore_checks TO hyperchat_app, hyperchat_readonly")
    op.execute("GRANT SELECT, INSERT ON public.obs_link_reveals TO hyperchat_app")
    op.execute("GRANT SELECT ON public.obs_link_reveals TO hyperchat_readonly")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM public.obs_link_reveals) THEN
                RAISE EXCEPTION 'downgrade of 9015 stopped: recorded OBS link reveals would be lost (nothing was changed)';
            END IF;
        END $$
    """)
    op.execute("DROP TRIGGER streamers_obs_links_owner_change ON public.streamers")
    op.execute("DROP TRIGGER obs_tokens_seal ON public.obs_tokens")
    op.execute("DROP TABLE public.obs_link_reveals")
    op.execute("DROP TABLE public.obs_link_restore_checks")
    op.execute("ALTER TABLE public.obs_tokens DROP CONSTRAINT obs_tokens_sealed_only_while_usable, "
               "DROP COLUMN token_sealed, DROP COLUMN token_key_id, DROP COLUMN home")
    for name in ("obs_link_home", "obs_tokens_seal", "streamers_obs_links_owner_change", "obs_link_reveals_append_only"):
        op.execute(f"DROP FUNCTION public.{name}()")
