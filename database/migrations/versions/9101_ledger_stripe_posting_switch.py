"""M-LB1: the Stripe ledger poster with an explicit owner activation switch, default OFF (launch blocker L-B1; owner
condition 2026-12-13: "Deployment alone must not automatically activate new Stripe shadow postings").

Revision ID: 9101  (PLACEHOLDER: the coordinator assigns the final number; down_revision is main's head at PR time)
Revises: 0093

0083's Stripe walker ledger_post_stripe_pending(integer) is EXECUTE hyperchat_ledger only, and that role is NOLOGIN, so no
process can post Stripe shadow entries. Granting the walker to 0087's poster role directly would start posting at the
first poster run after a deploy. Instead, two independent gates, both default off and both required:

* ledger_stripe_posting_switch   Gate 1, in the database, authoritative. Append-only for every role, the owner too
                                 (0067's ledger_entries_append_only, rows and TRUNCATE): one row per change, the newest
                                 row is the state, NO ROW = OFF. This migration inserts no row, so after deploy the state
                                 is OFF. No runtime role reads or writes it.
* ledger_set_stripe_posting(p_on, p_operator, p_approval_reference, p_reason)
                                 the only writer: SECURITY DEFINER, EXECUTE the owner only (run with psql by the operator
                                 after an owner go, 0092's convention). Refuses a blank operator or approval reference
                                 (and a reason outside 10-500 characters), and refuses to switch ON while 0083's walker is
                                 missing or ledger_payout_rules has no stripe row. Every change is an audit row.
* ledger_post_stripe_pending_gated(p_max)
                                 SECURITY DEFINER: while the switch is off it returns {"disabled": 0} and touches nothing;
                                 while on it calls 0083's ledger_post_stripe_pending(p_max) as the owner and returns its
                                 counts (0083's advisory lock and exactly-once keys still apply). EXECUTE
                                 hyperchat_ledger_poster only: never 0083's ungated walker, never the switch writer.
Gate 2 is the application setting ledger_poster_stripe_enabled (default false): app.ledger.poster calls the gated walker
only when it is true, so a deployed release issues no Stripe SQL until the operator intends it.

Nothing existing is replaced or re-granted: 0083's walker stays EXECUTE hyperchat_ledger only, 0087's two grants stay.
A self-check refuses unless the poster holds exactly the three walkers, no role but the owner executes the writer, only
the poster executes the gated walker, and nobody reads the switch table. Downgrade refuses while a switch change exists.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "9101"
down_revision = "0093"
branch_labels = None
depends_on = None


def _load(name: str) -> types.ModuleType:
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_9101", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUNTIME = _load("0088_stripe_monitor_recovery_reconciler.py").RUNTIME  # every runtime role (L-R1), the poster included
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))
POSTER = "hyperchat_ledger_poster"
TABLE = "public.ledger_stripe_posting_switch"
SETTER = "public.ledger_set_stripe_posting(boolean, text, text, text)"
GATED = "public.ledger_post_stripe_pending_gated(integer)"
UNGATED = "public.ledger_post_stripe_pending(integer)"  # 0083
WALKERS = ("public.ledger_post_pending(integer)", "public.agency_commission_post_pending(integer)", GATED)  # 0067, 0073

TABLE_SQL = f"""
    CREATE TABLE {TABLE} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        enabled boolean NOT NULL,
        changed_at timestamptz NOT NULL DEFAULT now(),
        changed_by text NOT NULL DEFAULT session_user,
        operator text NOT NULL CHECK (char_length(btrim(operator)) BETWEEN 1 AND 100),
        approval_reference text NOT NULL CHECK (char_length(btrim(approval_reference)) BETWEEN 1 AND 200),
        reason text NOT NULL CHECK (char_length(btrim(reason)) BETWEEN 10 AND 500)
    )
"""

SETTER_SQL = f"""
    CREATE FUNCTION public.ledger_set_stripe_posting(p_on boolean, p_operator text, p_approval_reference text,
                                                     p_reason text)
    RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF p_on IS NULL THEN
            RAISE EXCEPTION 'on or off must be given' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        IF COALESCE(btrim(p_approval_reference), '') = '' THEN
            RAISE EXCEPTION 'an approval reference is required' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        IF COALESCE(btrim(p_operator), '') = '' THEN
            RAISE EXCEPTION 'the operator is required' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        IF p_on AND (pg_catalog.to_regprocedure('{UNGATED}') IS NULL
                     OR NOT EXISTS (SELECT 1 FROM public.ledger_payout_rules r WHERE r.provider = 'stripe')) THEN
            RAISE EXCEPTION 'Stripe posting cannot be switched on: 0083''s walker or the stripe payout rule is missing'
                USING ERRCODE = 'check_violation';
        END IF;
        INSERT INTO {TABLE} (enabled, operator, approval_reference, reason)
        VALUES (p_on, p_operator, p_approval_reference, p_reason);
        RETURN p_on;
    END $$
"""

GATED_SQL = f"""
    CREATE FUNCTION public.ledger_post_stripe_pending_gated(p_max integer)
    RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        -- the newest switch row is the state; no row = off (the migration inserts none)
        IF NOT COALESCE((SELECT s.enabled FROM {TABLE} s ORDER BY s.id DESC LIMIT 1), false) THEN
            RETURN '{{"disabled": 0}}'::jsonb;
        END IF;
        RETURN public.ledger_post_stripe_pending(p_max);
    END $$
"""

_WALKER_OIDS = ", ".join(f"'{w}'::regprocedure" for w in WALKERS)
SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        bad text[] := '{{}}';
        r record;
    BEGIN
        -- the poster: exactly the three walkers among public's functions (0087's re-read, one walker more)
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_proc p
                   WHERE p.pronamespace = 'public'::regnamespace
                     AND has_function_privilege('{POSTER}', p.oid, 'EXECUTE') <> (p.oid IN ({_WALKER_OIDS}))
                     AND (p.oid IN ({_WALKER_OIDS}) OR NOT has_function_privilege('public', p.oid, 'EXECUTE'))) THEN
            bad := bad || 'the poster does not hold exactly the three walkers'::text;
        END IF;
        -- every role in the cluster: only the owner runs the writer, only the poster the gated walker, only
        -- hyperchat_ledger 0083's ungated walker, and nobody touches the switch table
        FOR r IN SELECT a.rolname FROM pg_catalog.pg_roles a
                 WHERE a.rolname <> current_user AND NOT a.rolsuper AND a.rolname NOT LIKE 'pg\\_%' LOOP
            IF has_function_privilege(r.rolname, '{SETTER}', 'EXECUTE') THEN
                bad := bad || format('%s EXECUTE the switch writer', r.rolname);
            END IF;
            IF has_function_privilege(r.rolname, '{GATED}', 'EXECUTE') <> (r.rolname = '{POSTER}') THEN
                bad := bad || format('%s EXECUTE the gated walker', r.rolname);
            END IF;
            IF has_function_privilege(r.rolname, '{UNGATED}', 'EXECUTE') <> (r.rolname = 'hyperchat_ledger') THEN
                bad := bad || format('%s EXECUTE 0083''s walker', r.rolname);
            END IF;
            IF has_table_privilege(r.rolname, '{TABLE}', 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
            THEN
                bad := bad || format('%s on the switch table', r.rolname);
            END IF;
        END LOOP;
        IF has_function_privilege('public', '{SETTER}', 'EXECUTE')
           OR has_function_privilege('public', '{GATED}', 'EXECUTE') THEN
            bad := bad || 'PUBLIC EXECUTE'::text;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_proc p
                   WHERE p.oid IN ('{SETTER}'::regprocedure, '{GATED}'::regprocedure)
                     AND (NOT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp'])) THEN
            bad := bad || 'a definer without search_path = pg_catalog, pg_temp'::text;
        END IF;
        IF EXISTS (SELECT 1 FROM {TABLE}) THEN
            bad := bad || 'a switch row exists'::text;
        END IF;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '9101 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(TABLE_SQL)
    op.execute(f"CREATE TRIGGER ledger_stripe_posting_switch_append_only BEFORE UPDATE OR DELETE ON {TABLE} "
               "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(f"CREATE TRIGGER ledger_stripe_posting_switch_append_only_truncate BEFORE TRUNCATE ON {TABLE} "
               "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(SETTER_SQL)
    op.execute(GATED_SQL)
    # 0007's default privileges gave the runtime roles DML and PUBLIC EXECUTE: revoke, then grant exactly
    op.execute(f"REVOKE ALL ON {TABLE} FROM {EVERYONE}")
    op.execute(f"REVOKE ALL ON FUNCTION {SETTER}, {GATED} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {GATED} TO {POSTER}")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {TABLE}) THEN
                RAISE EXCEPTION 'downgrade of 9101 stopped: a Stripe posting switch change exists (nothing was '
                                'changed); the operational rollback is switching it off';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {GATED}, {SETTER}")
    op.execute(f"DROP TABLE {TABLE}")
