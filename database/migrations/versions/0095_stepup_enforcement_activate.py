"""Audited activation of administrator MFA enforcement (P4): public.stepup_enforcement_activate(operator, reason).

Revision ID: 0095 (allocated by the coordinator, MERGE-QUEUE)
Revises: 0094 (shared ledger item 5, settlement records)

Before: enforcement could only be activated by hand-written SQL as hyperchat_owner, and the operator tool had no
activation command (only enforcement-draft). Now:
  * public.stepup_enforcement_activate(p_operator, p_reason): owner only (the operator tool,
    `python -m app.stepup.operator enforcement-activate`). It requires a non-empty operator and reason, locks the
    enforcement row (concurrent calls serialize), changes 'draft' -> 'active' once ('already_active' changes and records
    nothing), and stores the reason so the existing 0028 guard records it in the enforcement_changed event.
  * Activation stays refused by the existing guard (0025, 0028) while any active administrator has fewer than two active
    passkeys, and while no active administrator exists. The refusal raises inside the function, so the whole call rolls
    back: nothing is recorded and the state stays 'draft'.
  * SECURITY INVOKER with search_path = pg_catalog, pg_temp (no public); every object is schema-qualified.
  * EXECUTE is revoked from 0088's RUNTIME (every LOGIN runtime role, 0087's hyperchat_ledger_poster included) and
    PUBLIC, as 0093/0094; not 0091/0092's two-role pair. A self-check refuses the migration unless the function is owned
    by hyperchat_owner, is not a definer, has exactly that search_path, and no runtime role nor PUBLIC can execute it.
  * No passkey, grant, assurance or audit row is touched. This migration does not activate enforcement: activation is
    a separately approved operator step.

Downgrade drops the function only. The enforcement state and the guard are unchanged by the downgrade.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0095"
down_revision = "0094"
branch_labels = None
depends_on = None

FN = "public.stepup_enforcement_activate(text, text)"
REFUSE = "USING ERRCODE = 'insufficient_privilege'"


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0095", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUNTIME = tuple(_load("0088_stripe_monitor_recovery_reconciler.py").RUNTIME)  # every LOGIN runtime role (0087's poster)
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))  # the REVOKE and the self-check name every one of them
assert "hyperchat_ledger_poster" in RUNTIME and "hyperchat_stepup" in RUNTIME and "hyperchat_app" in RUNTIME


def _q(names) -> str:
    return ", ".join(f"'{n}'" for n in names)


def upgrade() -> None:
    op.execute(f"""
        CREATE FUNCTION public.stepup_enforcement_activate(p_operator text, p_reason text)
        RETURNS text LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        DECLARE current_state text;
        BEGIN
            IF current_user <> 'hyperchat_owner' THEN
                RAISE EXCEPTION 'operator only' {REFUSE};
            END IF;
            IF pg_catalog.btrim(coalesce(p_operator, '')) = '' OR pg_catalog.btrim(coalesce(p_reason, '')) = '' THEN
                RETURN 'operator_and_reason_required';
            END IF;
            IF pg_catalog.length(p_reason) > 500 OR pg_catalog.length(p_operator) > 200 THEN
                RETURN 'too_long';
            END IF;
            SELECT e.state INTO current_state FROM public.stepup_enforcement e FOR UPDATE;  -- concurrent calls serialize
            IF NOT FOUND THEN
                RAISE EXCEPTION 'the enforcement row is missing';
            END IF;
            IF current_state = 'active' THEN
                RETURN 'already_active';  -- nothing changed, nothing recorded
            END IF;
            -- The 0025/0028 guard refuses this UPDATE unless every active administrator has two active passkeys.
            UPDATE public.stepup_enforcement
            SET state = 'active', changed_by = pg_catalog.btrim(p_operator), change_reason = pg_catalog.btrim(p_reason);
            RETURN 'ok';
        END $$
    """)
    op.execute(f"REVOKE ALL ON FUNCTION {FN} FROM {EVERYONE}")
    op.execute(f"""
        DO $$
        DECLARE g text; bad text[] := '{{}}';
        BEGIN
            IF (SELECT r.rolname FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_roles r ON r.oid = p.proowner
                WHERE p.oid = '{FN}'::pg_catalog.regprocedure) <> 'hyperchat_owner' THEN
                bad := bad || 'owner is not hyperchat_owner'::text;
            END IF;
            IF (SELECT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp']::text[]
                FROM pg_catalog.pg_proc p WHERE p.oid = '{FN}'::pg_catalog.regprocedure) THEN
                bad := bad || 'not an invoker with search_path = pg_catalog, pg_temp'::text;
            END IF;
            FOREACH g IN ARRAY ARRAY[{_q((*RUNTIME, "public"))}] LOOP
                IF pg_catalog.has_function_privilege(g, '{FN}', 'EXECUTE') THEN
                    bad := bad || pg_catalog.format('%s EXECUTE', g);
                END IF;
            END LOOP;
            IF NOT pg_catalog.has_function_privilege('hyperchat_owner', '{FN}', 'EXECUTE') THEN
                bad := bad || 'hyperchat_owner cannot EXECUTE'::text;
            END IF;
            IF pg_catalog.cardinality(bad) > 0 THEN
                RAISE EXCEPTION '0095 stopped: %', pg_catalog.array_to_string(bad, '; ');
            END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {FN}")
