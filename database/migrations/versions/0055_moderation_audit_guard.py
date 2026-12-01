"""Moderation-status audit guard (security audit, owner 2026-12-01): a runtime role may change a donation's
moderation_status only together with its moderation_actions audit row, so no runtime moderation flip is silent.

Revision ID: 0055
Revises: 0054

The gap (coordinator, after 0053): 0053's donations_authenticity_guard gates payment_status, the provider payment id
and the status-token hash, but NOT moderation_status (OD-8: moderation stays a runtime power by design; the receive
and recovery definers set auto_approved / pending at completion as the owner). So a runtime role holding the
hyperchat_app / hyperchat_worker DB role (via SQL injection or a leaked DSN - neither found; this is defense in depth)
could `UPDATE public.donations SET moderation_status = 'approved'` directly, with no moderation_actions row. The 0031
donations_credit_writer then credits the donor total (it keys on payment_status='success' AND moderation_status IN
('approved','auto_approved')) with no audit trail, and the moderator decision / hide-unhide is bypassed silently.

What this closes, and what it cannot: moderation has no unforgeable external proof (unlike a Razorpay-signed webhook),
so a trigger CANNOT prevent a role that already controls the runtime credential from crediting - that role can also
INSERT a moderation_actions row to satisfy the guard. What it enforces is that every runtime-role moderation_status
change leaves an INDELIBLE audit row (0054 revoked UPDATE/DELETE on moderation_actions from the runtime roles), so a
silent, unaudited flip is impossible and reconciliation (credited donations <-> audit rows) is sound. Forging the
row's ATTRIBUTION (moderator_name / actor) stays possible - the same open class as the step-up actor-binding gap - and
is not addressed here.

donations_moderation_audit_guard: BEFORE UPDATE, FOR EACH ROW, NOT a definer, keyed on current_user in the six runtime
roles (verify.RUNTIME_ROLES), exactly as 0053's guard. Inside the receive / recovery definers current_user is the
owner, so the completion writes are exempt; SET ROLE cannot reach the owner. When a runtime role changes
moderation_status it requires a matching public.moderation_actions row (donation_id, new_status). The one runtime
writer of moderation_status is dashboard.DashboardRepository.moderate() -> _write_donation; that path is reordered to
INSERT the audit row BEFORE the donation UPDATE (an immediate trigger cannot see a row inserted afterwards; a DEFERRED
trigger would misjudge the owner definers' completion write as the committing runtime role). So migration 0055 and the
app release deploy together: a code-only rollback (DB forward, app back) makes moderation fail CLOSED (it errors, no
donation is mis-written), never open - the same stance as 0053.

Same-transaction matching (m.created_at >= now()): now() is the transaction start, and moderate() writes the audit row
with clock_timestamp() (always >= now()), so only a row written in THIS transaction counts; a historical row for the
same (donation_id, new_status) does not. So every runtime moderation_status change needs a FRESH audit row - no reuse
of an old one. The only residual is that a role controlling the runtime credential can still INSERT a row with a
forged moderator_name / actor: attribution is not provable at this layer (the same open class as the step-up
actor-binding gap). What IS enforced is detectability - an indelible, non-silent record of every runtime change.
"""

from alembic import op

revision = "0055"
down_revision = "0054"
branch_labels = None
depends_on = None

SP = "SET search_path = pg_catalog, pg_temp"
# verify.RUNTIME_ROLES (the 0053 guard keys on the same set; a unit test compares them)
RUNTIME_ROLES = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
                 "hyperchat_readonly")
GUARD = "public.donations_moderation_audit_guard()"
# every grantee at this head + PUBLIC: the guard is owner-only EXECUTE (a trigger fires it regardless of EXECUTE)
EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_stepup, "
            "hyperchat_readonly, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, PUBLIC")


def _lit(values) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


GUARD_SQL = f"""
    CREATE FUNCTION {GUARD} RETURNS trigger LANGUAGE plpgsql {SP} AS $$
    BEGIN
        -- current_user, not session_user: inside the receive and recovery definers it is the owner (0053 design)
        IF current_user::text IN {_lit(RUNTIME_ROLES)}
           AND NEW.moderation_status IS DISTINCT FROM OLD.moderation_status
           AND NOT EXISTS (SELECT 1 FROM public.moderation_actions m
                           WHERE m.donation_id = NEW.id AND m.new_status = NEW.moderation_status
                             AND m.created_at >= now()) THEN
            RAISE EXCEPTION 'a moderation status change needs its audit row'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END $$
"""


def upgrade() -> None:
    op.execute(GUARD_SQL)
    # A forged moderation_status change RAISEs, aborting the statement, so donations_credit_writer's work on the same
    # UPDATE rolls back too (trigger fire order is irrelevant: any guard RAISE rolls the whole statement back).
    op.execute("CREATE TRIGGER donations_moderation_audit_guard BEFORE UPDATE ON public.donations "
               "FOR EACH ROW EXECUTE FUNCTION public.donations_moderation_audit_guard()")
    op.execute(f"REVOKE ALL ON FUNCTION {GUARD} FROM {EVERYONE}")  # owner-only (as 0053's guard)


def downgrade() -> None:
    op.execute("DROP TRIGGER donations_moderation_audit_guard ON public.donations")
    op.execute(f"DROP FUNCTION {GUARD}")
