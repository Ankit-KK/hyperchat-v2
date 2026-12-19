"""The read-only role may execute the two payout calculation functions (gate P-9 item 5, Q-72).

Revision ID: 0111 (reserved by the owner 2026-12-15)
Revises: 0102  (TEMPORARY: 0110 at its turn; 0103-0110 are other drafts)

Two grants and nothing else: EXECUTE for hyperchat_readonly on
* ledger_payout_figures(uuid, timestamptz)  0075: one creator's payable balance and its parts;
* ledger_rule_tds(bigint, integer)          0067: the rounding rule the first one calls, arithmetic only.

Both keep their bodies, owner and settings. Both run with the CALLER's rights, and neither can write (STABLE and
IMMUTABLE), so hyperchat_readonly reads only what its existing SELECT grants already let it read, and V2's own figure
can be compared with V1's without copying the calculation. It gets no build, batch, approval or export function and no
table right, so it can create no payout instruction. No other role changes.

The self-check stops the migration if any of that is not so. The downgrade takes the two grants back.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0111"
down_revision = "0102"  # TEMPORARY: 0110 at its turn (see above)
branch_labels = None
depends_on = None

_SPEC = importlib.util.spec_from_file_location(f"_hyperchat_runtime_roles_for_{revision}",
                                               pathlib.Path(__file__).parent.parent / "runtime_roles.py")
_ROLES = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_ROLES)
ROLES_SQL = ", ".join(f"'{r}'" for r in (*_ROLES.ALL_RUNTIME, "public"))
READER = "hyperchat_readonly"
FIGURES = "public.ledger_payout_figures(uuid, timestamp with time zone)"
TDS = "public.ledger_rule_tds(bigint, integer)"

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        g text;
        f text;
        bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH f IN ARRAY ARRAY['{FIGURES}', '{TDS}'] LOOP
            FOREACH g IN ARRAY ARRAY[{ROLES_SQL}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = '{READER}') THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
            IF EXISTS (SELECT 1 FROM pg_proc p WHERE p.oid = f::regprocedure
                       AND (p.prosecdef OR p.provolatile = 'v')) THEN
                bad := bad || format('%s is a definer or may write', f);
            END IF;
        END LOOP;
        -- every function that can write a payout row is a ledger_payout_* definer (0075, 0090, 0097)
        SELECT bad || COALESCE(array_agg(format('{READER} EXECUTE %s', p.oid::regprocedure)), ARRAY[]::text[]) INTO bad
        FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname LIKE 'ledger\\_payout\\_%'
            AND p.oid <> '{FIGURES}'::regprocedure AND has_function_privilege('{READER}', p.oid, 'EXECUTE');
        SELECT bad || COALESCE(array_agg(format('{READER} writes %s', c.oid::regclass)), ARRAY[]::text[]) INTO bad
        FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
            AND has_table_privilege('{READER}', c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE');
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0111 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(f"GRANT EXECUTE ON FUNCTION {FIGURES}, {TDS} TO {READER}")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"REVOKE EXECUTE ON FUNCTION {FIGURES}, {TDS} FROM {READER}")
