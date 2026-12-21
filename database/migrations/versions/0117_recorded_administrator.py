"""The administrator a record names is the one who gave the passkey (row 20.5, Q-22, owner 2026-12-16). Draft:
deployment needs its own go.

Revision ID: 0117
Revises: 0116

stepup_consume checks the grant against the administrator and session the API names, and stepup_authorize checks its
action, target and parameters. Neither sees the administrator the operation then RECORDS: that name was the API's word.

* stepup_actor_guard(): one trigger function on every column in GUARDED, for an insert and for a change of that column,
  whichever role or function writes it. In a transaction that spent a passkey grant, a name other than the grant's
  administrator is refused and the whole operation rolls back. This covers the functions that take the administrator as
  an argument and also the rows the API writes itself (applications, invitations), and their bodies stay as they are.
* stepup_actor_records: append-only, one row per recorded name, with the grant that proves it. grant_id NULL means NOT
  proven by a passkey: an action that needs none, or any action while step-up is in draft. (With step-up enforced,
  stepup_authorize already refuses a passkey action without its grant.) A record without a name, written with a grant,
  gets the grant's administrator here. Names recorded before this migration have no row: unknown, never guessed.

Only a grant spent by THIS transaction counts: its transaction id and its time (now()) must both match. A restored
database starts with a lower transaction counter, so an old grant's id alone could come round again.

Not guarded here, because they already take or check the administrator of the grant: payout batches, exports and
manifests (0090, 0097), settlement imports and sync requests (0094, 0099), identity match decisions (0082), the creator
fee (0102), agency and creator classification (0108, 0110), commission releases (0113) and the account history (0114).
backend/tests/stepup/test_actor_guard_db.py keeps the whole list: it fails for a new function or
column that records an administrator and is neither guarded nor explained there.

Downgrade refuses (changing nothing) while a proven name is recorded.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0117"
down_revision = "0116"
branch_labels = None
depends_on = None

_PATH = pathlib.Path(__file__).parents[1] / "runtime_roles.py"
_SPEC = importlib.util.spec_from_file_location("_hyperchat_runtime_roles_0117", _PATH)
_ROLES = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_ROLES)
EVERYONE = _ROLES.everyone()

GUARD, RECORDS = "stepup_actor_guard", "stepup_actor_records"
# (table, column): an insert or a change of the column is checked. Two columns name the administrator who DECIDED on a
# row someone else created, so a row created without a name in a passkey transaction is not recorded as decided by that
# administrator. DECISIONS: hyperchat_app writes user_signups itself, so a decision that keeps the name already there,
# and a row inserted with a name, are checked too. kyc_payout_holds is written only by functions: its change is enough.
DECISIONS = {("user_signups", "reviewed_by"): "review_status"}
DECIDED_LATER = {("kyc_payout_holds", "cleared_by")}
GUARDED = (
    ("user_signups", "reviewed_by"), ("application_events", "actor_user_id"), ("user_invites", "invited_by"),
    ("creator_status_events", "actor_user_id"),
    ("kyc_events", "actor_user_id"), ("kyc_enforcement_events", "actor_user_id"), ("kyc_payout_holds", "cleared_by"),
    ("agency_application_events", "actor_user_id"), ("agency_owner_invites", "invited_by"),
    ("agency_affiliation_events", "actor_user_id"), ("agency_status_events", "actor_user_id"),
    ("agency_commission_rates", "set_by"), ("agency_invoice_thresholds", "set_by"),
    ("agency_invoice_events", "actor_user_id"), ("agency_payee_verifications", "verified_by"),
)

TABLE_SQL = f"""
    CREATE TABLE public.{RECORDS} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        at timestamptz NOT NULL DEFAULT now(),
        source_table text NOT NULL,
        source_id text NOT NULL,
        actor_user_id uuid NOT NULL,  -- no FK: the record keeps the administrator after the account is deleted
        grant_id uuid                 -- NULL: not proven by a passkey (no FK: a grant goes with its account)
    )
"""

GUARD_SQL = f"""
    CREATE FUNCTION public.{GUARD}() RETURNS trigger LANGUAGE plpgsql
    SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        v_actor uuid := (to_jsonb(NEW) ->> TG_ARGV[0])::uuid;
        v_grant uuid; v_user uuid; v_other boolean;
    BEGIN
        IF TG_OP = 'UPDATE' THEN  -- TG_ARGV[1]: the column that holds the decision, if any
            IF (v_actor IS NULL OR v_actor = (to_jsonb(OLD) ->> TG_ARGV[0])::uuid)
               AND to_jsonb(NEW) -> TG_ARGV[1] IS NOT DISTINCT FROM to_jsonb(OLD) -> TG_ARGV[1] THEN
                RETURN NULL;  -- no new name and no new decision (a deleted account empties the column)
            END IF;
        ELSIF TG_ARGV[1] IS NOT NULL AND v_actor IS NULL THEN
            RETURN NULL;  -- a new row nobody decided on
        END IF;
        SELECT (array_agg(g.id ORDER BY g.id))[1], (array_agg(g.user_id ORDER BY g.id))[1],
               bool_or(g.user_id <> v_actor)
          INTO v_grant, v_user, v_other
          FROM public.stepup_grants g
         WHERE g.consumed_txid = pg_current_xact_id_if_assigned() AND g.consumed_at = now();
        IF v_other THEN
            RAISE EXCEPTION 'the recorded administrator is not the one who gave the passkey (%.%)',
                TG_TABLE_NAME, TG_ARGV[0] USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF v_actor IS NOT NULL OR v_user IS NOT NULL THEN
            INSERT INTO public.{RECORDS} (source_table, source_id, actor_user_id, grant_id)
            VALUES (TG_TABLE_NAME, to_jsonb(NEW) ->> 'id', COALESCE(v_actor, v_user), v_grant);
        END IF;
        RETURN NULL;
    END $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{", ".join(f"'{r}'" for r in (*_ROLES.ALL_RUNTIME, "public"))}] LOOP
            FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                IF has_table_privilege(g, 'public.{RECORDS}', p) <> (g = 'hyperchat_readonly' AND p = 'SELECT') THEN
                    bad := bad || format('%s %s', g, p);
                END IF;
            END LOOP;
            IF has_function_privilege(g, 'public.{GUARD}()', 'EXECUTE') THEN
                bad := bad || format('%s EXECUTE', g);
            END IF;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '{revision} stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(TABLE_SQL)
    op.execute(f"CREATE INDEX {RECORDS}_source_idx ON public.{RECORDS} (source_table, source_id)")
    op.execute(f"CREATE TRIGGER {RECORDS}_append_only BEFORE UPDATE OR DELETE ON public.{RECORDS} "
               "FOR EACH ROW EXECUTE FUNCTION public.stepup_guard_events()")
    op.execute(f"CREATE TRIGGER {RECORDS}_append_only_truncate BEFORE TRUNCATE ON public.{RECORDS} "
               "FOR EACH STATEMENT EXECUTE FUNCTION public.stepup_refuse_truncate()")
    op.execute(GUARD_SQL)
    op.execute(f"REVOKE ALL ON public.{RECORDS} FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON public.{RECORDS} TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION public.{GUARD}() FROM {EVERYONE}")
    for table, column in GUARDED:
        decision = [DECISIONS[table, column]] if (table, column) in DECISIONS else []
        columns = [column, *decision]
        events = ("" if (table, column) in DECIDED_LATER else "INSERT OR ") + f"UPDATE OF {', '.join(columns)}"
        args = ", ".join(f"'{c}'" for c in columns)
        op.execute(f"CREATE TRIGGER {GUARD} AFTER {events} ON public.{table} "
                   f"FOR EACH ROW EXECUTE FUNCTION public.{GUARD}({args})")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT count(*) INTO n FROM public.{RECORDS} WHERE grant_id IS NOT NULL;
            IF n > 0 THEN
                RAISE EXCEPTION 'downgrade of {revision} refused: % administrator record(s) proven by a passkey exist '
                                '(nothing was changed)', n;
            END IF;
        END $$
    """)
    for table, _ in GUARDED:
        op.execute(f"DROP TRIGGER {GUARD} ON public.{table}")
    op.execute(f"DROP FUNCTION public.{GUARD}()")
    op.execute(f"DROP TABLE public.{RECORDS}")
