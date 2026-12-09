"""Audited activation of administrator MFA enforcement (P4): public.stepup_enforcement_activate(operator, reason).

Revision ID: pending_p4  (NUMBER RESERVED BY THE COORDINATOR, NOT YET ALLOCATED: rename the file and set the revision
and down_revision when the number is allocated; down_revision must be the newest merged migration at merge time)
Revises: 0084 (main's head at the time this was written)

Before: enforcement could only be activated by hand-written SQL as hyperchat_owner, and the operator tool had no
activation command (only enforcement-draft). Now:
  * public.stepup_enforcement_activate(p_operator, p_reason): owner only (the operator tool,
    `python -m app.stepup.operator enforcement-activate`). It requires a non-empty operator and reason, locks the
    enforcement row (concurrent calls serialize), changes 'draft' -> 'active' once ('already_active' changes and records
    nothing), and stores the reason so the existing 0028 guard records it in the enforcement_changed event.
  * Activation stays refused by the existing guard (0025, 0028) while any active administrator has fewer than two active
    passkeys, and while no active administrator exists. The refusal raises inside the function, so the whole call rolls
    back: nothing is recorded and the state stays 'draft'.
  * EXECUTE is revoked from PUBLIC and every runtime role. No passkey, grant, assurance or audit row is touched.

Downgrade drops the function only. The enforcement state and the guard are unchanged by the downgrade.
"""

from alembic import op

revision = "pending_p4"
down_revision = "0084"
branch_labels = None
depends_on = None

REFUSE = "USING ERRCODE = 'insufficient_privilege'"
EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_readonly, "
            "hyperchat_stepup, PUBLIC")


def upgrade() -> None:
    op.execute(f"""
        CREATE FUNCTION public.stepup_enforcement_activate(p_operator text, p_reason text)
        RETURNS text LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
        DECLARE current_state text;
        BEGIN
            IF current_user <> 'hyperchat_owner' THEN
                RAISE EXCEPTION 'operator only' {REFUSE};
            END IF;
            IF btrim(coalesce(p_operator, '')) = '' OR btrim(coalesce(p_reason, '')) = '' THEN
                RETURN 'operator_and_reason_required';
            END IF;
            IF length(p_reason) > 500 OR length(p_operator) > 200 THEN
                RETURN 'too_long';
            END IF;
            SELECT state INTO current_state FROM public.stepup_enforcement FOR UPDATE;  -- concurrent calls serialize
            IF NOT FOUND THEN
                RAISE EXCEPTION 'the enforcement row is missing';
            END IF;
            IF current_state = 'active' THEN
                RETURN 'already_active';  -- nothing changed, nothing recorded
            END IF;
            -- The 0025/0028 guard refuses this UPDATE unless every active administrator has two active passkeys.
            UPDATE public.stepup_enforcement
            SET state = 'active', changed_by = btrim(p_operator), change_reason = btrim(p_reason);
            RETURN 'ok';
        END $$
    """)
    op.execute(f"REVOKE ALL ON FUNCTION public.stepup_enforcement_activate(text, text) FROM {EVERYONE}")


def downgrade() -> None:
    op.execute("DROP FUNCTION public.stepup_enforcement_activate(text, text)")
