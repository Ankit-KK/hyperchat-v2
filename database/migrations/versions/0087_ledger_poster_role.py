"""Ledger poster role: the shadow ledger gets a caller (audit 2026-12-06 6.1B; coordinator option C, 2026-12-06).

Revision ID: 0087  (allocated by the coordinator; down_revision is the repository's head at PR time)
Revises: 0086

The 0067 and 0073 writers had no caller: hyperchat_ledger is NOLOGIN, and 0067 pins it so (its self-check and the
PAY-15 verifier). Rather than amend a merged migration, the poster process (python -m app.ledger.poster,
deploy/systemd/hyperchat[-prod]-ledger-poster.*) logs in as a NEW role, hyperchat_ledger_poster (deploy/postgres/
roles.sql: LOGIN NOINHERIT, CONNECTION LIMIT 1, statement_timeout 60s, no memberships, mapped only to its own OS user),
the 0065 hyperchat_rates pattern. This migration grants it USAGE on schema public and EXECUTE on the two pending
walkers only:
* ledger_post_pending(integer)            (0067) -> ledger_post_donation, as the owner (SECURITY DEFINER)
* agency_commission_post_pending(integer) (0073) -> agency_commission_post, as the owner
Not the single-donation writers, the payout build (0075) or any table: the walkers find their own work, and the writers
check no caller name (every rule is in their bodies; posted_by records session_user). hyperchat_ledger keeps exactly
what it had (NOLOGIN, nothing logs in as it). Nothing is created or replaced; no body changes. Stripe's walkers (W7,
0083) are granted in a follow-up.

The migration stops, changing nothing, while the role is missing (roles.sql first, as for 0053, 0054 and 0065), and
after the grants re-reads that the role holds exactly this. Downgrade revokes the grants.
"""

from alembic import op

revision = "0087"
down_revision = "0086"
branch_labels = None
depends_on = None

ROLE = "hyperchat_ledger_poster"
WALKERS = ("public.ledger_post_pending(integer)", "public.agency_commission_post_pending(integer)")


def upgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}' AND rolcanlogin AND NOT rolinherit
                           AND NOT rolsuper AND NOT rolcreaterole AND NOT rolcreatedb AND NOT rolreplication
                           AND NOT rolbypassrls) THEN
                RAISE EXCEPTION '0087 stopped: run deploy/postgres/roles.sql first ({ROLE}, LOGIN NOINHERIT; '
                                'nothing was changed)';
            END IF;
        END $$
    """)
    op.execute(f"GRANT USAGE ON SCHEMA public TO {ROLE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(WALKERS)} TO {ROLE}")
    # re-read: the two walkers and schema USAGE, nothing else (no other function, no table, no membership)
    walkers = ", ".join(f"'{w}'::regprocedure" for w in WALKERS)
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_proc p
                       WHERE p.pronamespace = 'public'::regnamespace
                         AND has_function_privilege('{ROLE}', p.oid, 'EXECUTE') <> (p.oid IN ({walkers}))
                         AND (p.oid IN ({walkers}) OR NOT has_function_privilege('public', p.oid, 'EXECUTE')))
               OR EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                          WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
                            AND (has_table_privilege('{ROLE}', c.oid, 'SELECT') OR has_table_privilege('{ROLE}', c.oid, 'INSERT')
                                 OR has_table_privilege('{ROLE}', c.oid, 'UPDATE') OR has_table_privilege('{ROLE}', c.oid, 'DELETE')
                                 OR has_table_privilege('{ROLE}', c.oid, 'TRUNCATE')))
               OR EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members m JOIN pg_catalog.pg_roles a ON a.oid = m.member
                          JOIN pg_catalog.pg_roles b ON b.oid = m.roleid WHERE '{ROLE}' IN (a.rolname, b.rolname))
               OR has_schema_privilege('{ROLE}', 'public', 'CREATE') THEN
                RAISE EXCEPTION '0087 stopped: {ROLE} holds rights beyond the two ledger walkers';
            END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute(f"REVOKE EXECUTE ON FUNCTION {', '.join(WALKERS)} FROM {ROLE}")
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {ROLE}")
