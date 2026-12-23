"""Creator sign-in data only through its own role (row 20.7, Q-16, owner 2026-12-16). Deployment needs its own go.

Revision ID: 0118
Revises: 0117

Migration 0024 kept the API's general role away from ADMINISTRATOR sign-ins. Everybody else's stayed open to it: one SQL
injection anywhere in the API could read every password hash, set a new password, insert a session, link a Google
account, issue a reset link, or simply make itself a creator's owner.

* READS names, per runtime role, the columns of the six sign-in tables it may still read. Nobody but hyperchat_auth
  reads a password hash, an invitation's token hash, a reset or verification link, or a linked identity.
  hyperchat_app keeps the session columns its own check reads on every request.
* hyperchat_app and hyperchat_worker lose every write on the six tables. hyperchat_app gets back exactly what it does:
  extend or end a session, withdraw an invitation, and the daily cleanup's deletes of those two.
* PURGES: the daily cleanup of the links asks a function of the owner (as jobs_purge, 0054). It deletes only links that
  expired more than a day ago and answers a number.
* streamers_owner_guard: streamers.user_id decides who may act for a creator, so only hyperchat_auth (and the owner role,
  for migrations and the legacy import) may change it. It asks the SESSION's role: a SECURITY DEFINER function called by
  another role runs as the owner and must not open this door.
* hyperchat_auth gets what the operations that move to it need: the owner transfer, the first owner and the application
  invitation (app.admin). It never reads an OBS token's hash. The legacy password import (database/etl) also runs as it
  now, so the import ledger (0017) moves from hyperchat_app to it.

hyperchat_stepup's own column grants (0025) are unchanged. The release that contains this migration is needed: with an
older one EVERY signed-in request fails, because its user read on each request names lockout columns that hyperchat_app
can no longer read (and it writes owners and invitations as that role). deploy/tools/check-release-head.sh refuses that
mix before a start. Downgrade restores the previous grants exactly.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0118"
down_revision = "0117"
branch_labels = None
depends_on = None

_PATH = pathlib.Path(__file__).parents[1] / "runtime_roles.py"
_SPEC = importlib.util.spec_from_file_location("_hyperchat_runtime_roles_0118", _PATH)
_ROLES = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_ROLES)
EVERYONE = _ROLES.everyone()

APP, WORKER = _ROLES.DEFAULT_DML
READONLY, AUTH, STEPUP = "hyperchat_readonly", "hyperchat_auth", "hyperchat_stepup"
TABLES = ("users", "sessions", "user_identities", "password_reset_tokens", "user_invites", "user_email_tokens")
_INVITE = ("id", "email", "role", "streamer_id", "invited_by", "expires_at", "accepted_at", "accepted_user_id",
           "revoked_at", "created_at", "signup_id")  # not token_hash
READS = {
    APP: {
        "users": ("id", "email", "username", "role", "streamer_id", "is_active", "email_verified_at",
                  "legacy_supabase_user_id"),
        "sessions": ("id", "user_id", "token_hash", "created_at", "last_seen_at", "idle_expires_at",
                     "absolute_expires_at", "revoked_at"),
        "user_invites": _INVITE,
    },
    READONLY: {
        "users": ("id", "email", "username", "role", "streamer_id", "is_active", "failed_login_attempts",
                  "locked_until", "legacy_supabase_user_id", "email_verified_at", "email_verified_via",
                  "password_changed_at", "last_login_at", "created_at", "updated_at"),  # not password_hash
        "user_invites": _INVITE,
    },
}
UPDATES = {APP: {"sessions": ("last_seen_at", "idle_expires_at", "revoked_at"), "user_invites": ("revoked_at",)}}
DELETES = {APP: ("sessions", "user_invites")}
PURGES = {f"public.{t}_purge(boolean)": t for t in ("password_reset_tokens", "user_email_tokens")}
LEDGER = "public.d1_hash_import_ledger"
STEPUP_READS = {"users": ("id", "email", "role", "is_active"),  # migration 0025, unchanged
                "sessions": ("id", "user_id", "revoked_at", "idle_expires_at", "absolute_expires_at")}

GUARD = "streamers_owner_guard"
GUARD_SQL = f"""
    CREATE FUNCTION public.{GUARD}() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF session_user <> '{AUTH}' AND NOT pg_has_role(session_user, '{_ROLES.OWNER}', 'MEMBER') THEN
            RAISE EXCEPTION 'a creator''s owner is changed only by the authentication role'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END $$
"""


def purge_sql(signature: str, table: str) -> str:
    return f"""
        CREATE FUNCTION {signature.replace("(boolean)", "(p_dry_run boolean)")}
        RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            n bigint;
        BEGIN
            IF p_dry_run THEN
                SELECT count(*) INTO n FROM public.{table} WHERE expires_at < now() - interval '1 day';
            ELSE
                DELETE FROM public.{table} WHERE expires_at < now() - interval '1 day';
                GET DIAGNOSTICS n = ROW_COUNT;
            END IF;
            RETURN n;
        END $$
    """


def expected() -> set[str]:
    """'role table column privilege' ('*' for a table privilege): all a runtime role but hyperchat_auth holds here."""
    held = {f"{r} {t} {c} SELECT" for r, tables in {**READS, STEPUP: STEPUP_READS}.items()
            for t, columns in tables.items() for c in columns}
    held |= {f"{r} {t} {c} UPDATE" for r, tables in UPDATES.items() for t, columns in tables.items() for c in columns}
    return held | {f"{r} {t} * DELETE" for r, tables in DELETES.items() for t in tables}


def _array(values) -> str:
    return "ARRAY[" + ", ".join(f"'{v}'" for v in sorted(values)) + "]::text[]"


def self_check() -> str:
    roles = [r for r in _ROLES.ALL_RUNTIME if r != AUTH]
    return f"""
        DO $$
        DECLARE v_wrong text;
        BEGIN
            WITH held AS (
                SELECT format('%s %s %s %s', r.rolname, c.relname, a.attname, p.priv) AS h
                FROM pg_roles r CROSS JOIN pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0
                     AND NOT a.attisdropped CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']) p(priv)
                WHERE r.rolname = ANY ({_array(roles)}) AND c.relnamespace = 'public'::regnamespace
                  AND c.relname = ANY ({_array(TABLES)}) AND has_column_privilege(r.oid, c.oid, a.attnum, p.priv)
                UNION ALL
                SELECT format('%s %s * %s', r.rolname, c.relname, p.priv)
                FROM pg_roles r CROSS JOIN pg_class c CROSS JOIN unnest(ARRAY['DELETE', 'TRUNCATE', 'TRIGGER']) p(priv)
                WHERE r.rolname = ANY ({_array(roles)}) AND c.relnamespace = 'public'::regnamespace
                  AND c.relname = ANY ({_array(TABLES)}) AND has_table_privilege(r.oid, c.oid, p.priv))
            SELECT string_agg(coalesce(h.h, 'missing: ' || e.e), '; ') INTO v_wrong
            FROM held h FULL JOIN unnest({_array(expected())}) e(e) ON e.e = h.h
            WHERE h.h IS NULL OR e.e IS NULL;
            IF v_wrong IS NOT NULL THEN
                RAISE EXCEPTION 'migration {revision}: rights on the sign-in tables differ: %', v_wrong;
            END IF;
        END $$
    """


def upgrade() -> None:
    tables = ", ".join(f"public.{t}" for t in TABLES)
    op.execute(f"REVOKE ALL ON {tables} FROM {APP}, {WORKER}, {READONLY}")
    for privilege, grants in (("SELECT", READS), ("UPDATE", UPDATES)):
        for role, by_table in grants.items():
            for table, columns in by_table.items():
                op.execute(f"GRANT {privilege} ({', '.join(columns)}) ON public.{table} TO {role}")
    for role, names in DELETES.items():
        op.execute(f"GRANT DELETE ON {', '.join('public.' + t for t in names)} TO {role}")

    for signature, table in PURGES.items():
        op.execute(purge_sql(signature, table))
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM {EVERYONE}")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {APP}")

    op.execute(GUARD_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION public.{GUARD}() FROM {EVERYONE}")
    op.execute(f"CREATE TRIGGER aab_{GUARD} BEFORE UPDATE ON public.streamers FOR EACH ROW "
               f"WHEN (NEW.user_id IS DISTINCT FROM OLD.user_id) EXECUTE FUNCTION public.{GUARD}()")

    # What the owner transfer, the first owner and the application invitation need beyond 0024's grants.
    op.execute(f"GRANT UPDATE (invite_id) ON public.user_signups TO {AUTH}")
    op.execute(f"GRANT INSERT ON public.application_events TO {AUTH}")
    op.execute(f"GRANT SELECT (streamer_id, is_active, expires_at, revoked_at) ON public.obs_tokens TO {AUTH}")
    op.execute(f"GRANT EXECUTE ON FUNCTION public.kyc_revoke_grace(uuid, text, uuid) TO {AUTH}")
    op.execute(f"REVOKE ALL ON {LEDGER} FROM {APP}")
    op.execute(f"GRANT SELECT, INSERT ON {LEDGER} TO {AUTH}")
    op.execute(self_check())


def downgrade() -> None:
    op.execute(f"REVOKE ALL ON {LEDGER} FROM {AUTH}")
    op.execute(f"GRANT SELECT, INSERT ON {LEDGER} TO {APP}")
    for signature in PURGES:
        op.execute(f"DROP FUNCTION {signature}")
    op.execute(f"REVOKE EXECUTE ON FUNCTION public.kyc_revoke_grace(uuid, text, uuid) FROM {AUTH}")
    op.execute(f"REVOKE SELECT (streamer_id, is_active, expires_at, revoked_at) ON public.obs_tokens FROM {AUTH}")
    op.execute(f"REVOKE INSERT ON public.application_events FROM {AUTH}")
    op.execute(f"REVOKE UPDATE (invite_id) ON public.user_signups FROM {AUTH}")
    op.execute(f"DROP TRIGGER aab_{GUARD} ON public.streamers")
    op.execute(f"DROP FUNCTION public.{GUARD}()")
    tables = ", ".join(f"public.{t}" for t in TABLES)
    op.execute(f"REVOKE ALL ON {tables} FROM {APP}, {WORKER}, {READONLY}")  # the column grants go too
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {tables} TO {APP}, {WORKER}")
    op.execute(f"GRANT SELECT ON {tables} TO {READONLY}")
