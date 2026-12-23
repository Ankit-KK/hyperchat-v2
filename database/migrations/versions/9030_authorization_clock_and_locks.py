"""An approval, its passkey and its session stay valid until the protected action is finished (owner 2026-12-23, 0140).
Draft: deployment needs its own go.

Revision ID: 9030 (placeholder; 0140 is allocated and is taken at the merge, after 0139)
Revises: 9029 (0139), which put six of the nine under the payment verifier's watch

Nine functions change their text. Names, arguments, results, owners and rights stay; no table, right or stored row changes.

* stepup_consume holds the approval, the administrator, the passkey and the session, in that order, until the caller's
  transaction ends, and asks after the locks. Withdrawing the passkey, signing out, switching the account off or removing
  the role therefore comes first and is seen, or waits for the action. Only the approval's own passkey and session count.
* admin_account_record does the same for the session it records when there is no approval.
* stepup_session_aal, stepup_guard_challenges and auth_guard_sessions decide nothing that a lock would protect: for them
  only the time changes.
* An expiry is compared with clock_timestamp(): now() is the start of the transaction, so a transaction opened in time
  outlived its approval. The boundary is the same everywhere, app.stepup.verifier included: at expires_at it is over.
  What is stored (consumed_at, created_at, used_at) stays now(): other functions recognise their own transaction by it.
* The two that lock refuse REPEATABLE READ and SERIALIZABLE: an old view would hide what was committed before the lock.

* stepup_approve_credential (operator only) locks the account before the passkey, as stepup_recover_admin does.
  kyc_change_creator_status, kyc_restrict_creator and onboarding_issue_invite lock the named administrator's account
  before the creator, as the owner transfer does from this release on. Nothing else about the four changes.

Lock order: accounts (in id order), approval, passkey, session, creator, then every other row or advisory lock. An approval
belongs to one action, so stepup_consume may take it before the account. app.admin and app.dashboard follow the same order.

What it cannot do: an expiry between the last check and the commit does not stop the action; and a live session does not
prove who asked (ADM-IMPERSONATE-RESIDUAL and ADM-SESSION-FORGE stay open). The downgrade restores the earlier texts and so
reopens the gaps.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "9030"
down_revision = "9029"
branch_labels = None
depends_on = None

HERE = pathlib.Path(__file__)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_9030", HERE.with_name(name))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _inline(filename: str) -> list[str]:
    """The statements of a migration that keeps its functions inside upgrade()."""
    module, statements = _load(filename), []
    module.op = types.SimpleNamespace(execute=statements.append)
    module.upgrade()
    return statements


def _function(statements: list[str], name: str) -> str:
    (sql,) = [s for s in statements if f"CREATE FUNCTION public.{name}(" in s]
    return sql.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)


def _change(sql: str, *changes: tuple[str, str]) -> str:
    for old, new in changes:
        assert sql.count(old) == 1, old
        sql = sql.replace(old, new)
    return sql


_RECORDS = _load("9025_audit_record_rights.py")
_GUARD = _RECORDS.isolation_guard
_, _RESTRICT, _STATUS, _INVITE = _RECORDS.NAMED_SQL  # the first, kyc_revoke_grace, locks the account first already
_ACCOUNT_FIRST = {"kyc_restrict_creator": _RESTRICT, "kyc_change_creator_status": _STATUS, "onboarding_issue_invite": _INVITE}
_STEPUP = _inline("0025_stepup_core.py")
OLD_SQL = {
    "stepup_consume": _function(_STEPUP, "stepup_consume"),
    "stepup_session_aal": _function(_STEPUP, "stepup_session_aal"),
    "stepup_guard_challenges": _function(_STEPUP, "stepup_guard_challenges"),
    "admin_account_record": _function([_load("0114_admin_account_history.py").RECORD_SQL], "admin_account_record"),
    "stepup_approve_credential": _function(_STEPUP, "stepup_approve_credential"),
    "auth_guard_sessions": _function(_inline("0024_admin_auth_boundary.py"), "auth_guard_sessions"),
    **_ACCOUNT_FIRST,
}

_LIVE_NOW = "s.idle_expires_at > now() AND s.absolute_expires_at > now()"
_LIVE_CLOCK = "s.idle_expires_at > clock_timestamp() AND s.absolute_expires_at > clock_timestamp()"
NEW_SQL = {
    "stepup_consume": _change(
        OLD_SQL["stepup_consume"],
        ("        BEGIN\n", "        BEGIN\n" + _GUARD("stepup_consume")),
        ("            IF g.expires_at <= now() THEN RETURN 'expired'; END IF;\n",
         "            IF g.expires_at <= clock_timestamp() THEN RETURN 'expired'; END IF;\n"
         "            -- each lock is held until the caller's transaction ends; each check is a new statement after it\n"),
        ("            IF NOT EXISTS (SELECT 1 FROM public.webauthn_credentials c",
         "            PERFORM 1 FROM public.webauthn_credentials held WHERE held.id = g.credential_id FOR SHARE;\n"
         "            IF NOT EXISTS (SELECT 1 FROM public.webauthn_credentials c"),
        ("            IF NOT EXISTS (SELECT 1 FROM public.sessions s",
         "            PERFORM 1 FROM public.sessions held WHERE held.id = g.session_id FOR SHARE;\n"
         "            IF NOT EXISTS (SELECT 1 FROM public.sessions s"),
        (_LIVE_NOW, _LIVE_CLOCK),
        ("            UPDATE public.stepup_grants SET consumed_at",
         "            IF g.expires_at <= clock_timestamp() THEN RETURN 'expired'; END IF;  -- the locks may have waited\n"
         "            UPDATE public.stepup_grants SET consumed_at")),
    "stepup_session_aal": _change(
        OLD_SQL["stepup_session_aal"], ("a.expires_at > now()", "a.expires_at > clock_timestamp()"),
        (_LIVE_NOW, _LIVE_CLOCK)),
    "stepup_guard_challenges": _change(OLD_SQL["stepup_guard_challenges"], (_LIVE_NOW, _LIVE_CLOCK)),
    "admin_account_record": _change(
        OLD_SQL["admin_account_record"],
        ("    BEGIN\n", "    BEGIN\n" + _GUARD("admin_account_record")),
        ("            SELECT u.id INTO v_actor FROM public.sessions s",
         "            PERFORM 1 FROM public.users held WHERE held.id = p_user FOR SHARE;\n"
         "            PERFORM 1 FROM public.sessions held WHERE held.id = p_session FOR SHARE;\n"
         "            SELECT u.id INTO v_actor FROM public.sessions s"),
        (_LIVE_NOW, _LIVE_CLOCK)),
    "stepup_approve_credential": _change(
        OLD_SQL["stepup_approve_credential"],
        ("            SELECT c2.* INTO c FROM",
         "            PERFORM 1 FROM public.users held WHERE held.email = p_email::citext FOR SHARE;\n"
         "            SELECT c2.* INTO c FROM")),
    "auth_guard_sessions": _change(
        OLD_SQL["auth_guard_sessions"], ("OLD.idle_expires_at <= now()", "OLD.idle_expires_at <= clock_timestamp()"),
        ("OLD.absolute_expires_at <= now()", "OLD.absolute_expires_at <= clock_timestamp()")),
    **{name: _change(sql, (_GUARD(name), _GUARD(name) +
                           "            PERFORM 1 FROM public.users held WHERE held.id = p_actor FOR SHARE;\n"))
       for name, sql in _ACCOUNT_FIRST.items()},
}


def upgrade() -> None:
    for sql in NEW_SQL.values():
        op.execute(sql)


def downgrade() -> None:
    for sql in OLD_SQL.values():
        op.execute(sql)
