"""Every function that takes an administrator's name asks for one who is signed in (owner 2026-12-23, 0137). Draft:
deployment needs its own go.

Revision ID: 9027 (placeholder; 0137 is allocated and is taken at the merge, after 0136)
Revises: 9026 (0136)

hyperchat_app may call 25 functions here with an administrator's id. 24 asked only whether that account is an active
administrator, and kyc_apply_refresh asked nothing, so a caller could name an administrator who never signed in. Now the
name needs a session too: not expired (idle and absolute), not revoked. 24 texts change; agency_invoice_payment_record
and _correct ask through agency_invoice_payment_write, which no runtime role may run.

Three more had the gap and are NOT touched here, up or down: 0122 replaces ledger_admin_entries, ledger_admin_summary
and ledger_settlement_preview and gives them the check. The two reads here ask 0122's admin_session_present as well.

* An invitation that an API role writes itself (hyperchat_auth: an ordinary one, or one with a passkey) names such an
  administrator too, never nobody. An unnamed one would read as an automatic one. Automatic invitations come from
  onboarding_issue_invite, which runs as its owner and is not asked again: 0038 and 9025 rule its name.

* The refusal is the one each function already had: 'not_authorized', or false for agency_owner_invite_withdraw.
  kyc_apply_refresh gains 'not_authorized', before anything else. Didit's webhook does not call it and names nobody.
* Every passkey call stays where it was. A session never replaces a passkey.
* The first question locks nothing. Each function that writes asks 9025's admin_session_hold again, after its own locks
  and before its first write: that holds the administrator and one session until the transaction ends. Without a passkey
  that is some live session of theirs, not necessarily the one of the request. agency_affiliation_activate asks twice,
  because it may write identity cases first; its second refusal is an error, so those are undone.
* Every function, the two reads too, refuses REPEATABLE READ and SERIALIZABLE: an old view would hide a revocation.
* Same signatures, results, owners, search paths and execute rights. One trigger and its function, which nobody may
  run, are new. No table, role, right or stored row changes.

What it cannot do (both stay open in the defect tracker):
* ADM-IMPERSONATE-RESIDUAL: the database gets a name, not the session of the person asking. A taken-over API can name
  another administrator who is signed in at that moment. Only a passkey ties an action to a person.
* ADM-SESSION-FORGE: hyperchat_auth signs people in, so it can create a session, and the API's Linux account may log in
  as it. This stops a caller that has hyperchat_app only.

Each text is the newest earlier one with these additions; database/tests/test_admin_session_functions.py fails when an
earlier migration has a newer text. The downgrade restores them and so reopens the gap.
"""

import importlib.util
import pathlib
import re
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
        "ledger_admin_creator_rates": [fees.HISTORY_SQL],
        "ledger_admin_fx": [reads.FX_SQL],
        "creator_classify": [_load("0110_creator_classification.py").CLASSIFY_SQL],
        "kyc_clear_payout_hold": kyc,
        "kyc_apply_refresh": kyc,
    }


def _function(statements: list[str], name: str) -> str:
    (sql,) = [s for s in statements if f"FUNCTION public.{name}(" in s and "AS $$" in s]
    return sql if "CREATE OR REPLACE FUNCTION" in sql else _once(sql, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")


_RECORDS = _load("9025_audit_record_rights.py")
EVERYONE = _RECORDS.EVERYONE
SIGNED_IN = _RECORDS._present("p_actor")
_ACTIVE = "EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active)"
_ACTIVE_U = "EXISTS (SELECT 1 FROM public.users u WHERE u.id = p_actor AND u.role = 'admin' AND u.is_active)"
_EMAIL = "FROM public.users u WHERE u.id = p_actor AND u.role = 'admin' AND u.is_active"
CHECKS = {  # what asked for an active administrator, where it is not _ACTIVE, and what asks now
    **{f"ledger_admin_{name}": (_ACTIVE_U, "public.admin_session_present(p_actor)")
       for name in ("creator_rates", "fx")},  # 0122: a STABLE read would answer from before the session ended
    "ledger_creator_rate_set": (_EMAIL + ";", f"{_EMAIL}\n            AND {SIGNED_IN};"),  # it keeps the address
    "kyc_apply_refresh": ("        BEGIN\n", f"""        BEGIN
            IF NOT {SIGNED_IN} THEN
                RETURN 'not_authorized';
            END IF;
"""),
}

OLD_SQL = {name: _function(statements, name) for name, statements in _sources().items()}
READS = ("ledger_admin_creator_rates", "ledger_admin_fx")  # a lock would protect nothing
# What the second check stands before, where that is not the call of stepup_authorize.
BEFORE = {
    "agency_owner_invite_withdraw": "            UPDATE public.agency_owner_invites SET",
    "agency_affiliation_resolve": "            IF p_decision = 'clear' THEN",  # refusing one needs no passkey
    "agency_affiliation_activate": "        -- 0082, in this transaction: open any missing case",
    "agency_termination_request_decide": "        IF p_decision = 'refuse' THEN",
    "agency_verification_record": "        IF p_action = 'revoke' THEN",  # outside its blocks: undoing one unlocks
    "agency_invoice_payment_write": "        IF p_corrects IS NULL THEN\n            PERFORM public.stepup_authorize(",
    "kyc_apply_refresh": "            IF p_observed_at IS NULL",
    # these three answer 'not_authorized' to another administrator's passkey themselves
    "agency_classify": "        UPDATE public.agencies SET classification",
    "creator_classify": "        INSERT INTO public.creator_classification_events",
    "ledger_creator_rate_set": "        PERFORM set_config('hyperchat.ledger_rate_writer', 'ledger_creator_rate_set', true)",
}
SIGNED_OUT = "the administrator is no longer signed in"  # app/routers/agency_invitations.py answers it with 403


def _authorize(sql: str) -> str:
    (line,) = re.findall(r"^ *(?:PERFORM|IF) public\.stepup_authorize\(", sql, re.M)
    return line


def _hold(name: str, sql: str) -> str:
    """The second check, refusing as the first one does."""
    place = BEFORE.get(name) or _authorize(sql)
    pad = place[:len(place) - len(place.lstrip())]
    refuse = "RETURN false;" if name == "agency_owner_invite_withdraw" else re.search(
        r"RETURN QUERY SELECT 'not_authorized'::text[^;]*; RETURN;|RETURN 'not_authorized';", sql)[0]
    check = f"{pad}IF NOT public.admin_session_hold(p_actor) THEN\n{pad}    %s\n{pad}END IF;\n"
    sql = _once(sql, place, check % refuse + place)
    if name == "agency_affiliation_activate":
        sql = _once(sql, _authorize(sql), check % f"RAISE EXCEPTION '{SIGNED_OUT}' {_RECORDS.REFUSE};" + _authorize(sql))
    return sql


def _new(name: str, sql: str) -> str:
    sql = _once(sql, *CHECKS.get(name, (_ACTIVE, SIGNED_IN)))
    if name not in READS:
        sql = _hold(name, sql)
    if "transaction_isolation" not in sql:  # 9024 gave its function the guard
        sql = sql.replace("BEGIN\n", "BEGIN\n" + _RECORDS.isolation_guard(name), 1)
    return sql


NEW_SQL = {name: _new(name, sql) for name, sql in OLD_SQL.items()}

INVITE_GUARD = "user_invites_administrator"
INVITE_SQL = f"""
    CREATE FUNCTION public.{INVITE_GUARD}() RETURNS trigger LANGUAGE plpgsql
    SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF NOT public.admin_session_hold(NEW.invited_by) THEN
            RAISE EXCEPTION 'an invitation names an administrator who is signed in'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END $$
"""
# After 0024's and 0027's guards (name order), so a missing passkey is still what a caller hears first. An update cannot
# change the name: 0027's guard refuses it.
INVITE_TRIGGER_SQL = f"""
    CREATE TRIGGER {INVITE_GUARD} BEFORE INSERT ON public.user_invites
        FOR EACH ROW WHEN (current_user IN ('hyperchat_app', 'hyperchat_auth'))
        EXECUTE FUNCTION public.{INVITE_GUARD}()
"""


def upgrade() -> None:
    for sql in NEW_SQL.values():
        op.execute(sql)
    op.execute(INVITE_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION public.{INVITE_GUARD}() FROM {EVERYONE}")
    op.execute(INVITE_TRIGGER_SQL)


def downgrade() -> None:
    op.execute(f"DROP TRIGGER {INVITE_GUARD} ON public.user_invites")
    op.execute(f"DROP FUNCTION public.{INVITE_GUARD}()")
    for sql in OLD_SQL.values():
        op.execute(sql)
