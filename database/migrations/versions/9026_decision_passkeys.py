"""A passkey for rejecting a creator application, rejecting an agency application, and an administrator's rename of a
creator; the audit log says which records a passkey proves (owner 2026-12-22, SR-A1-2). Draft: deployment needs its own
go.

Revision ID: 9026 (placeholder; 0136 is allocated and is taken at the merge, after 0135)
Revises: 9025 (0135)

* The three need a grant in every enforcement state, draft too. The parameters are read from the rows being written:
    application.reject          application:<id>          {email, reason, reviewed_at_us}
    agency.application.reject   agency-application:<id>   {email, organization_name, reason}
    creator.rename              creator:<id>              {name, old_name}
  reviewed_at_us: when the application was last decided (microseconds since 1970, or null), so an approval given before
  a reopening does not reject it again after. An agency application is decided once and never reopened; its state is its
  version. old_name is the creator's version: a rename in between makes the approval stale.
* An application cannot be created already rejected either (0027 refused only 'approved'), and
  a rejection's reason never changes afterwards.
* 0078's own rejection (an agency invitation refused by an existing creator) names nobody and stays without one: only a
  trigger's statement can be that deep, and the API's roles can create none.
* A creator's name changes only with its record: at commit, every change by the API's roles has a row in
  streamer_name_changes from the same transaction with exactly the old and the new name. So a rename cannot skip its
  record, and through it the passkey, and old_name is now true.
* admin_record_proof(table, id): 'passkey', 'session' or NULL for one record of stepup_actor_records (0117, 9025), for
  the audit log. It says nothing else, and hyperchat_app still cannot read that table.

What it cannot do: a rename says whether the owner or an administrator made it, and the API says which. A compromised
API could rename a creator in its owner's name, as it can do anything else the owner may do without a passkey.

No stored row changes. The downgrade restores every text and refuses while a challenge for one of the actions exists (it
is audit history the older CHECK cannot hold).
"""

import importlib.util
import pathlib

from alembic import op

revision = "9026"
down_revision = "9025"
branch_labels = None
depends_on = None

HERE = pathlib.Path(__file__)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_9026", HERE.with_name(name))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(sql: str, old: str, new: str) -> str:
    assert sql.count(old) == 1, old
    return sql.replace(old, new)


_RECORDS = _load("9025_audit_record_rights.py")
EVERYONE, REFUSE, SEC = _RECORDS.EVERYONE, _RECORDS.REFUSE, _RECORDS.SEC
API_ROLES = _load("0037_stepup_sec_a_anchors.py").API_ROLES
# the newest earlier migration that widened stepup_challenges.action
OLD_ACTIONS = _load(max(p.name for p in HERE.parent.glob("[0-9]*.py") if p.name[:4] < revision[:4]
                        and "\nACTIONS = " in p.read_text(encoding="utf-8"))).ACTIONS
NEW_ACTIONS = ("application.reject", "agency.application.reject", "creator.rename")
ACTIONS = (*OLD_ACTIONS, *NEW_ACTIONS)  # app.stepup.canonical.ACTIONS


def _needs(action: str, target: str, params: str, anchor: str) -> str:
    """Claims the grant given for exactly this, or refuses, in draft too."""
    return (f"IF public.stepup_authorize('{action}', {target},\n                       {params},\n"
            f"                       '{anchor}') IS NULL THEN\n"
            f"                    RAISE EXCEPTION 'step-up required: {action} needs a passkey grant, in draft too' "
            f"{REFUSE};\n                END IF;")


REJECT_GUARD = "stepup_guard_application_reject"
REJECT_TRIGGER = f"zz_{REJECT_GUARD}"  # last: it sees the row as it is stored, after every other refusal
REJECT_GUARD_SQL = f"""
    CREATE FUNCTION public.{REJECT_GUARD}() RETURNS trigger LANGUAGE plpgsql {SEC} AS $$
    BEGIN
        IF TG_OP = 'INSERT' THEN  -- 0027 refuses only 'approved'
            IF session_user IN {API_ROLES} AND NEW.review_status = 'rejected' THEN
                RAISE EXCEPTION 'an application starts unreviewed' {REFUSE};
            END IF;
            RETURN NEW;
        END IF;
        IF session_user IN {API_ROLES} AND NEW.review_status = OLD.review_status
           AND NEW.rejection_reason IS DISTINCT FROM OLD.rejection_reason THEN
            RAISE EXCEPTION 'the reason of a rejection is the one approved with it' {REFUSE};
        END IF;
        IF session_user IN {API_ROLES} AND NEW.review_status = 'rejected' AND OLD.review_status IS DISTINCT FROM 'rejected'
           AND NOT (NEW.reviewed_by IS NULL AND pg_trigger_depth() > 1) THEN  -- 0078's own statement
                {_needs("application.reject", "'application:' || NEW.id",
                        "jsonb_build_object('email', lower(NEW.email::text), 'reason', NEW.rejection_reason, "
                        "'reviewed_at_us', (extract(epoch FROM OLD.reviewed_at) * 1000000)::bigint)",
                        "user_signups.reject")}
        END IF;
        RETURN NEW;
    END $$
"""

RENAME_GUARD_SQL = _once(_once(_RECORDS.RENAME_GUARD_SQL, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"),
                         "        END IF;\n        RETURN NEW;", f"""        END IF;
        IF NEW.actor_via = 'admin' THEN  -- streamer_rename_recorded() checks old_name against the creator
                {_needs("creator.rename", "'creator:' || NEW.streamer_id",
                        "jsonb_build_object('name', NEW.new_name, 'old_name', NEW.old_name)",
                        "streamer_name_changes.insert")}
        END IF;
        RETURN NEW;""")
OLD_RENAME_GUARD_SQL = _once(_RECORDS.RENAME_GUARD_SQL, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")

RECORDED = "streamer_rename_recorded"
RECORDED_SQL = f"""
    CREATE FUNCTION public.{RECORDED}() RETURNS trigger LANGUAGE plpgsql {SEC} AS $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.streamer_name_changes n WHERE n.streamer_id = NEW.id
                       AND n.old_name = OLD.streamer_name AND n.new_name = NEW.streamer_name AND n.created_at = now()) THEN
            RAISE EXCEPTION 'a creator''s name changes only together with its record' {REFUSE};
        END IF;
        RETURN NULL;
    END $$
"""

OLD_PROVES_SQL = _once(_RECORDS.PROVES_SQL, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
_LAST = "('agency.verification.record', 'agency_payee_verifications', NULL, 'agency_id')"
PROVES_SQL = _once(OLD_PROVES_SQL, _LAST, f"""{_LAST},
            ('application.reject', 'user_signups', 'rejected', 'id'),
            ('application.reject', 'application_events', 'reject', 'signup_id'),
            ('agency.application.reject', 'agency_application_events', 'reject', 'application_id'),
            ('creator.rename', 'streamer_name_changes', NULL, 'streamer_id')""")

_AGENCIES = _load("0062_agency_applications.py")


def _agency_reject_sql() -> str:
    """0062's agency_application_reject, never re-created since."""
    statements: list[str] = []
    _AGENCIES.op = type("Op", (), {"execute": staticmethod(statements.append)})
    _AGENCIES.upgrade()
    (sql,) = [s for s in statements if "CREATE FUNCTION public.agency_application_reject(" in s]
    return sql.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")


OLD_AGENCY_REJECT_SQL = _agency_reject_sql()
# refused before anything is written, after every other refusal; the grant must match what is stored below
AGENCY_REJECT_SQL = _once(OLD_AGENCY_REJECT_SQL, "            UPDATE public.agency_applications SET", """\
            IF public.stepup_authorize('agency.application.reject', 'agency-application:' || a.id,
                   jsonb_build_object('email', a.contact_email, 'organization_name', a.organization_name,
                                      'reason', reason), 'agency_applications.reject') IS NULL THEN
                RETURN 'step_up_required';
            END IF;
            UPDATE public.agency_applications SET""")

PROOF = "public.admin_record_proof(text, text)"
# xact: a record from before 9025 may carry a grant that was given for something else
PROOF_SQL = f"""
    CREATE FUNCTION public.admin_record_proof(p_table text, p_id text) RETURNS text LANGUAGE sql STABLE {SEC} AS $$
        SELECT CASE WHEN bool_or(r.grant_id IS NOT NULL AND r.xact IS NOT NULL) THEN 'passkey'
                    WHEN bool_and(r.grant_id IS NULL) THEN 'session' END
        FROM public.stepup_actor_records r WHERE r.source_table = p_table AND r.source_id = p_id
    $$
"""


def _action_check(actions) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute("ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({', '.join(f"'{a}'" for a in actions)}))")


def upgrade() -> None:
    _action_check(ACTIONS)
    for sql in (REJECT_GUARD_SQL, RECORDED_SQL, PROOF_SQL):
        op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION public.{REJECT_GUARD}(), public.{RECORDED}(), {PROOF} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {PROOF} TO hyperchat_app")
    for sql in (PROVES_SQL, RENAME_GUARD_SQL, AGENCY_REJECT_SQL):
        op.execute(sql)
    op.execute(f"CREATE TRIGGER {REJECT_TRIGGER} BEFORE INSERT OR UPDATE OF review_status, rejection_reason ON public.user_signups "
               f"FOR EACH ROW EXECUTE FUNCTION public.{REJECT_GUARD}()")
    op.execute(f"CREATE CONSTRAINT TRIGGER {RECORDED} AFTER UPDATE OF streamer_name ON public.streamers "
               f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (session_user IN {API_ROLES} "
               f"AND NEW.streamer_name IS DISTINCT FROM OLD.streamer_name) EXECUTE FUNCTION public.{RECORDED}()")


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.stepup_challenges
                       WHERE action IN ({', '.join(f"'{a}'" for a in NEW_ACTIONS)})) THEN
                RAISE EXCEPTION 'downgrade of {revision} stopped: passkey challenges for its actions exist (nothing was '
                                'changed); the operational rollback is a restore';
            END IF;
        END $$
    """)
    op.execute(f"DROP TRIGGER {RECORDED} ON public.streamers")
    op.execute(f"DROP TRIGGER {REJECT_TRIGGER} ON public.user_signups")
    for sql in (OLD_AGENCY_REJECT_SQL, OLD_RENAME_GUARD_SQL, OLD_PROVES_SQL):
        op.execute(sql)
    op.execute(f"DROP FUNCTION public.{REJECT_GUARD}(), public.{RECORDED}(), {PROOF}")
    _action_check(OLD_ACTIONS)
