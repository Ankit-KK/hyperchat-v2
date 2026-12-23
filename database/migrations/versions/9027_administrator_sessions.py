"""Every function that takes an administrator's name asks for one who is signed in (owner 2026-12-23, 0137). Draft:
deployment needs its own go.

Revision ID: 9027 (placeholder; 0137 is allocated and is taken at the merge, after 0136)
Revises: 9026 (0136)

hyperchat_app may call 28 functions with an administrator's id. 27 asked only whether that account is an active
administrator, and kyc_apply_refresh asked nothing, so a caller could name an administrator who never signed in. Now the
name needs a session too: not expired (idle and absolute), not revoked. 27 texts change; agency_invoice_payment_record
and _correct ask through agency_invoice_payment_write, which no runtime role may run.

* The refusal is the one each function already had: 'not_authorized', or false for agency_owner_invite_withdraw.
  kyc_apply_refresh gains 'not_authorized', before anything else. Didit's webhook does not call it and names nobody.
* Every passkey call stays where it was. A session never replaces a passkey.
* 9025 also takes a session that ended in this same transaction, for an administrator who ends their own. None of these
  functions ends an administrator's session, so here an ended one is refused.
* Same signatures, results, owners, search paths and execute rights; no table, role, right or stored row changes.

What it cannot do (both stay open in the defect tracker):
* ADM-IMPERSONATE-RESIDUAL: the database gets a name, not the session of the person asking. A taken-over API can name
  another administrator who is signed in at that moment. Only a passkey ties an action to a person.
* ADM-SESSION-FORGE: hyperchat_auth signs people in, so it can create a session, and the API's Linux account may log in
  as it. This stops a caller that has hyperchat_app only.

Each text is the newest earlier one with one replacement; database/tests/test_admin_session_functions.py fails when an
earlier migration has a newer text. The downgrade restores them and so reopens the gap.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "9027"
down_revision = "9026"
branch_labels = None
depends_on = None

HERE = pathlib.Path(__file__)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_9027", HERE.with_name(name))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(sql: str, old: str, new: str) -> str:
    assert sql.count(old) == 1, old
    return sql.replace(old, new)


def _inline(filename: str) -> list[str]:
    """The statements of a migration that keeps its functions inside upgrade()."""
    module, statements = _load(filename), []
    module.op = types.SimpleNamespace(execute=statements.append)
    module.upgrade()
    return statements


def _sources() -> dict[str, list[str]]:
    holds, activation = _load("0080_agency_suspension_holds.py"), _load("0104_agency_verification_activation.py")
    payments, reads = _load("0106_agency_invoice_payments.py"), _load("0100_ledger_payout_block_reasons.py")
    fees, accounts, kyc = _load("0102_ledger_creator_fee_hardening.py"), _inline("0063_agency_accounts.py"), _inline(
        "0041_kyc_pan_evidence.py")
    return {
        "agency_application_approve": _inline("0062_agency_applications.py"),
        "agency_application_reject": [_load("9026_decision_passkeys.py").AGENCY_REJECT_SQL],
        "agency_owner_invite_issue": accounts,
        "agency_owner_invite_withdraw": accounts,
        "agency_affiliation_resolve": _inline("0064_agency_invitations.py"),
        "agency_affiliation_activate": [activation.ACTIVATE_SQL],
        "agency_affiliation_terminate": [holds.NEW_TERMINATE],
        "agency_termination_request_decide": [_load("0120_agency_termination_requests.py").DECIDE_SQL],
        "agency_classify": [_load("0108_agency_classification.py").CLASSIFY_SQL],
        "agency_close": [holds.NEW_CLOSE],
        "agency_suspend": [holds.SUSPEND_SQL],
        "agency_reinstate": [holds.REINSTATE_SQL],
        "agency_verification_record": [_load("9024_agency_verification_binding.py").RECORD_SQL],
        "agency_commission_rate_set": [_load("0081_agency_margins.py").NEW_SET],
        "agency_invoice_threshold_set": [holds.NEW_SET],
        "agency_invoice_decide": [activation.DECIDE_SQL],
        "agency_invoice_payment_write": [payments.WRITE_SQL],
        "agency_invoice_payment_void": [payments.VOID_SQL],
        "ledger_creator_rate_set": [fees.SET_SQL],
        "ledger_settlement_preview": [_load("0094_ledger_settlement_records.py").PREVIEW_SQL],
        "ledger_admin_creator_rates": [fees.HISTORY_SQL],
        "ledger_admin_entries": [_load("0093_ledger_admin_reads.py").ENTRIES_SQL],
        "ledger_admin_fx": [reads.FX_SQL],
        "ledger_admin_summary": [reads.SUMMARY_SQL],
        "creator_classify": [_load("0110_creator_classification.py").CLASSIFY_SQL],
        "kyc_clear_payout_hold": kyc,
        "kyc_apply_refresh": kyc,
    }


def _function(statements: list[str], name: str) -> str:
    (sql,) = [s for s in statements if f"FUNCTION public.{name}(" in s and "AS $$" in s]
    return sql if "CREATE OR REPLACE FUNCTION" in sql else _once(sql, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")


# 9025's check without its exception for a session this transaction ended
SIGNED_IN = _once(_load("9025_audit_record_rights.py")._present("p_actor"),
                  "(live.revoked_at IS NULL OR live.revoked_at = now())", "live.revoked_at IS NULL")
_ACTIVE = "EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active)"
_ACTIVE_U = "EXISTS (SELECT 1 FROM public.users u WHERE u.id = p_actor AND u.role = 'admin' AND u.is_active)"
_EMAIL = "FROM public.users u WHERE u.id = p_actor AND u.role = 'admin' AND u.is_active"
CHECKS = {  # what asked for an active administrator, where it is not _ACTIVE, and what asks now
    **{f"ledger_admin_{name}": (_ACTIVE_U, SIGNED_IN) for name in ("creator_rates", "entries", "fx", "summary")},
    "ledger_settlement_preview": (
        "EXISTS (SELECT 1 FROM public.users u WHERE u.id = p_actor AND u.is_active AND u.role = 'admin')", SIGNED_IN),
    "ledger_creator_rate_set": (_EMAIL + ";", f"{_EMAIL}\n            AND {SIGNED_IN};"),  # it keeps the address
    "kyc_apply_refresh": ("        BEGIN\n", f"""        BEGIN
            IF NOT {SIGNED_IN} THEN
                RETURN 'not_authorized';
            END IF;
"""),
}

OLD_SQL = {name: _function(statements, name) for name, statements in _sources().items()}
NEW_SQL = {name: _once(sql, *CHECKS.get(name, (_ACTIVE, SIGNED_IN))) for name, sql in OLD_SQL.items()}


def upgrade() -> None:
    for sql in NEW_SQL.values():
        op.execute(sql)


def downgrade() -> None:
    for sql in OLD_SQL.values():
        op.execute(sql)
