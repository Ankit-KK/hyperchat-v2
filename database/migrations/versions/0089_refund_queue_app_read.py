"""B5: the API reads the refund queue (SELECT only) so admins can list it.

Revision ID: 0089
Revises: 0077 (main head when written; rebased onto the then-current head before merge)

0076 gave payment_refund_queue (the view) and payment_refund_confirmations SELECT to hyperchat_readonly only, so the
admin route GET /api/v1/admin/payments/refund-queue (running as hyperchat_app) could not read them. This grants
hyperchat_app SELECT on exactly those two relations: no INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES or TRIGGER, and
nothing else changes. Confirmations are still written only by payment_refund_confirm (0076, SECURITY DEFINER).

The view runs with its owner's rights (no security_invoker), so SELECT on it does not reach system_alerts or
payment_integrity_current for the app beyond the view's own columns.

The self-check pins both relations' ACLs for every runtime role and PUBLIC; the downgrade revokes the two grants and
re-checks 0076's exact ACLs.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0089"
down_revision = "0077"
branch_labels = None
depends_on = None

RELATIONS = ("public.payment_refund_queue", "public.payment_refund_confirmations")


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0089", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUNTIME = _load("0077_agency_invoice_scan.py").RUNTIME  # every runtime role up to 0077, the invoice scanner included


def _self_check(app_reads: bool) -> None:
    roles = ", ".join(f"'{r}'" for r in (*RUNTIME, "public"))
    app = "(r = 'hyperchat_app' AND p = 'SELECT')" if app_reads else "false"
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
    op.execute(f"GRANT SELECT ON {', '.join(RELATIONS)} TO hyperchat_app")
    _self_check(app_reads=True)


def downgrade() -> None:
    op.execute(f"REVOKE SELECT ON {', '.join(RELATIONS)} FROM hyperchat_app")
    _self_check(app_reads=False)
