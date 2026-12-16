"""B5: the API reads the refund queue view (SELECT only) so admins can list it.

Revision ID: 0089
Revises: 0088 (main's head; re-pointed at each rebase)

0076 gave payment_refund_queue (the view) and payment_refund_confirmations SELECT to hyperchat_readonly only, so the
admin route GET /api/v1/admin/payments/refund-queue (running as hyperchat_app) could not read the queue. This grants
hyperchat_app SELECT on the view only: nothing on payment_refund_confirmations or any other base table. Confirmations
are still written only by payment_refund_confirm (0076, SECURITY DEFINER).

The view runs with its owner's rights (no security_invoker), so SELECT on it does not reach the confirmations,
system_alerts or payment_integrity_current for the app beyond the view's own columns.

The self-check pins both relations' ACLs for every runtime role and PUBLIC; the downgrade revokes the grant and
re-checks 0076's exact ACLs.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0089"
down_revision = "0088"
branch_labels = None
depends_on = None

VIEW = "public.payment_refund_queue"
RELATIONS = (VIEW, "public.payment_refund_confirmations")


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0089", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUNTIME = _load("0088_stripe_monitor_recovery_reconciler.py").RUNTIME  # every runtime role, 0087's poster role included


def _self_check(app_reads: bool) -> None:
    roles = ", ".join(f"'{r}'" for r in (*RUNTIME, "public"))
    app = f"(rel = '{VIEW}' AND r = 'hyperchat_app' AND p = 'SELECT')" if app_reads else "false"
    op.execute(f"""
        DO $$
        DECLARE rel text; r text; p text;
        BEGIN
            FOREACH rel IN ARRAY ARRAY[{", ".join(f"'{x}'" for x in RELATIONS)}] LOOP
                FOREACH r IN ARRAY ARRAY[{roles}] LOOP
                    FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES',
                                             'TRIGGER'] LOOP
                        IF has_table_privilege(r, rel, p) <> ((r = 'hyperchat_readonly' AND p = 'SELECT') OR {app})
                        THEN
                            RAISE EXCEPTION '0089 stopped: % has % on % beyond the design', r, p, rel;
                        END IF;
                    END LOOP;
                END LOOP;
            END LOOP;
        END $$
    """)


def upgrade() -> None:
    # the verifier watches the view from this head, so its whole ACL is stated here (0076's readonly SELECT re-granted)
    op.execute(f"REVOKE ALL ON {VIEW} FROM PUBLIC, {', '.join(RUNTIME)}")
    op.execute(f"GRANT SELECT ON {VIEW} TO hyperchat_app, hyperchat_readonly")
    _self_check(app_reads=True)


def downgrade() -> None:
    op.execute(f"REVOKE SELECT ON {VIEW} FROM hyperchat_app")
    _self_check(app_reads=False)
