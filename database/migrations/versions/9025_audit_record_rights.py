"""Audit records say what happened, when, and who did it: the API's roles lose the rights to write anything else
(SR-A1-3, SR-A1-4, SR-A1-6, SR-A1-8; owner 2026-12-22). Draft: deployment needs its own go.

Revision ID: 9025 (placeholder; 0135 is allocated and is taken at the merge, after 0134)
Revises: 0121 (temporary)

What the API's login roles write themselves (what an owner-rights function writes is not checked; those that take an
administrator's name check it themselves, below):

* application_events, streamer_name_changes: INSERT on the columns the application fills only, never id or created_at.
  A trigger refuses an event that does not match what this same transaction did to the application or the creator, and a
  name that is not an active administrator with a live session (for a rename by the owner: not the creator's owner).
  Without a name only a note may be written (the worker's automatic outcome).
* creator_status_events: no INSERT. Its two writers are owner-rights functions.
* user_signups: who reviewed and when is written only together with the decision, at that moment, and never changed
  afterwards. Only 0078's automatic refusal (a trigger's own statement) names nobody.
* users: hyperchat_auth no longer chooses or changes an account's id (INSERT and UPDATE on every other column). An id
  that a history still names after its account is gone is never given to a new account.
* streamers: no DELETE (hyperchat_app, hyperchat_worker). No application code deletes a creator.
* kyc_change_creator_status, onboarding_issue_invite (hyperchat_lifecycle), kyc_restrict_creator, kyc_revoke_grace
  (hyperchat_app; the last one hyperchat_auth too): the name must be an active administrator with a live session. Before,
  a signed-out one was enough, or for the KYC two any id. The first two answer 'not_authorized', as they did for an
  account that is no active administrator; the KYC two raise. An automatic invitation still names nobody.
* Before the first write, admin_session_hold (no runtime role may run it) checks again and holds the administrator's
  account row and a session until the transaction ends. Ending the session, switching the account off or removing the
  role then waits for the write, or came first and refuses it. With a passkey it is the passkey's own session; without
  one it is some live session of that administrator, not necessarily the one of the request. Expiry is compared with the
  real clock, so a transaction opened before the expiry gets no longer. READ COMMITTED only: a stricter level would
  check what the transaction's start saw.
* Exempt, since they take no name and record nobody: onboarding_auto_activate, and 0078's trigger function
  agency_affiliation_refused_rejects_application. kyc_revoke_grace does not check again inside
  kyc_change_creator_status, which has checked the same name.

For everyone:
* A transaction with a passkey records only that passkey's administrator, whichever comes first. 0117 refuses another
  name after the spending; now the spending refuses when another name was recorded before it, or another
  administrator's passkey was spent. stepup_actor_records.xact says which transaction wrote a record (NULL: before this
  migration). An administrator's rename of a creator is recorded there too.
* A record says "proven" (grant_id) only for a row that the passkey's own action writes about the passkey's own target
  (PROVES). Before, any row written in the same transaction was marked as proven.
* Four columns keep the administrator's id after the account is deleted, as 0114 did for nine others.

What it cannot do: in a transaction without a passkey the API's role itself says who is acting, so a taken-over API can
still make a real change under the name of an administrator who is signed in. Such a name is recorded as not proven (0117).
A rename's old name is what the API says.

No stored row changes. The downgrade restores every right, text and foreign key, and refuses, changing nothing, while one
of the four columns names a deleted account.
"""

import importlib.util
import pathlib

from alembic import op

revision = "9025"
down_revision = "0121"
branch_labels = None
depends_on = None
HERE = pathlib.Path(__file__).resolve()


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:12]}_for_9025", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(sql: str, old: str, new: str) -> str:
    assert sql.count(old) == 1, old
    return sql.replace(old, new)


_ROLES = _load(HERE.parents[1] / "runtime_roles.py")
EVERYONE = _ROLES.everyone()
REFUSE = "USING ERRCODE = 'insufficient_privilege'"
SEC = "SECURITY DEFINER SET search_path = pg_catalog, pg_temp"
API = "('hyperchat_app', 'hyperchat_auth')"
EVENT_COLUMNS = "signup_id, action, actor_user_id, note, streamer_id, invite_id"  # admin/applications.py
RENAME_COLUMNS = "streamer_id, old_name, new_name, actor_user_id, actor_via"  # dashboard/repository.py
KEPT = (("user_signups", "reviewed_by"), ("agency_applications", "reviewed_by"), ("agencies", "created_by"),
        ("agency_affiliations", "decided_by"))


def _present(who: str) -> str:
    """An active administrator who is signed in now, by the real clock. It locks nothing: a write also needs HOLD_SQL.
    Long aliases: some functions that take this text have a variable named s."""
    return (f"EXISTS (SELECT 1 FROM public.sessions live JOIN public.users person ON person.id = live.user_id "
            f"WHERE person.id = {who} AND person.role = 'admin' AND person.is_active AND live.revoked_at IS NULL "
            "AND live.idle_expires_at > clock_timestamp() AND live.absolute_expires_at > clock_timestamp())")


def isolation_guard(name: str) -> str:
    """The first statement of a function that decides on what is committed now."""
    return f"""            IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION '{name} needs READ COMMITTED' USING ERRCODE = 'invalid_transaction_state';
            END IF;
"""


# The check before a write. Lock order: the account, then its session, as everything that changes an account.
HOLD_SQL = f"""
    CREATE FUNCTION public.admin_session_hold(p_actor uuid) RETURNS boolean LANGUAGE plpgsql {SEC} AS $$
        DECLARE v_held uuid[];
        BEGIN
{isolation_guard("admin_session_hold")}\
            IF EXISTS (SELECT 1 FROM public.stepup_grants spent
                       WHERE spent.consumed_txid = pg_current_xact_id_if_assigned() AND spent.user_id <> p_actor) THEN
                RAISE EXCEPTION 'the recorded administrator is not the one who gave the passkey' {REFUSE};
            END IF;
            PERFORM 1 FROM public.users person WHERE person.id = p_actor FOR SHARE;
            SELECT array_agg(DISTINCT spent.session_id) INTO v_held FROM public.stepup_grants spent
            WHERE spent.consumed_txid = pg_current_xact_id_if_assigned() AND spent.user_id = p_actor;
            IF v_held IS NOT NULL THEN  -- the passkey's own session: another live one is no substitute
                PERFORM 1 FROM public.sessions live WHERE live.id = ANY (v_held) ORDER BY live.id FOR SHARE;
            ELSE  -- no passkey, so nothing names a session: hold one that is live
                SELECT ARRAY[live.id] INTO v_held FROM public.sessions live
                WHERE live.user_id = p_actor AND live.revoked_at IS NULL
                  AND live.idle_expires_at > clock_timestamp() AND live.absolute_expires_at > clock_timestamp()
                ORDER BY live.absolute_expires_at DESC, live.id LIMIT 1 FOR SHARE;
            END IF;
            -- a new statement: it reads what was committed before the locks were granted
            RETURN v_held IS NOT NULL
                AND EXISTS (SELECT 1 FROM public.users person
                            WHERE person.id = p_actor AND person.role = 'admin' AND person.is_active)
                AND NOT EXISTS (SELECT 1 FROM unnest(v_held) held (id) WHERE NOT EXISTS (
                        SELECT 1 FROM public.sessions live
                        WHERE live.id = held.id AND live.user_id = p_actor AND live.revoked_at IS NULL
                          AND live.idle_expires_at > clock_timestamp()
                          AND live.absolute_expires_at > clock_timestamp()));
        END $$
"""


EVENT_GUARD_SQL = f"""
    CREATE FUNCTION public.application_events_guard() RETURNS trigger LANGUAGE plpgsql {SEC} AS $$
    DECLARE a public.user_signups%ROWTYPE;
    BEGIN
        IF NEW.actor_user_id IS NULL THEN
            IF NEW.action <> 'note' THEN
                RAISE EXCEPTION 'an application''s % names its administrator', NEW.action {REFUSE};
            END IF;
            RETURN NEW;
        ELSIF NOT public.admin_session_hold(NEW.actor_user_id) THEN
            RAISE EXCEPTION 'an application event names an administrator who is signed in' {REFUSE};
        ELSIF NEW.action = 'note' THEN
            RETURN NEW;
        END IF;
        SELECT * INTO a FROM public.user_signups x WHERE x.id = NEW.signup_id;
        IF (CASE NEW.action  -- in parentheses: plpgsql would end the IF at the first THEN
               WHEN 'invite' THEN a.review_status = 'approved' AND a.invite_id = NEW.invite_id
                   AND a.streamer_id = NEW.streamer_id
                   AND EXISTS (SELECT 1 FROM public.user_invites i WHERE i.id = NEW.invite_id AND i.signup_id = a.id
                               AND i.invited_by = NEW.actor_user_id AND i.created_at = now())
               ELSE a.reviewed_by = NEW.actor_user_id AND a.reviewed_at = now() AND CASE NEW.action
                   WHEN 'approve' THEN a.review_status = 'approved' AND a.streamer_id = NEW.streamer_id
                   WHEN 'reject' THEN a.review_status = 'rejected' AND a.rejection_reason = NEW.note
                   WHEN 'reopen' THEN a.review_status = 'submitted' END
           END) IS NOT TRUE
           OR EXISTS (SELECT 1 FROM public.application_events e WHERE e.signup_id = NEW.signup_id
                      AND e.action = NEW.action AND e.created_at = now()) THEN
            RAISE EXCEPTION 'this transaction did not % the application, or already recorded it', NEW.action {REFUSE};
        END IF;
        RETURN NEW;
    END $$
"""

RENAME_GUARD_SQL = f"""
    CREATE FUNCTION public.streamer_name_changes_guard() RETURNS trigger LANGUAGE plpgsql {SEC} AS $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.streamers c WHERE c.id = NEW.streamer_id AND c.streamer_name = NEW.new_name
                       AND c.updated_at = now() AND (NEW.actor_via <> 'owner' OR c.user_id = NEW.actor_user_id))
           OR EXISTS (SELECT 1 FROM public.streamer_name_changes n WHERE n.streamer_id = NEW.streamer_id
                      AND n.created_at = now()) THEN
            RAISE EXCEPTION 'this transaction did not give the creator this name, or already recorded it' {REFUSE};
        ELSIF NEW.actor_via = 'admin' AND NOT public.admin_session_hold(NEW.actor_user_id) THEN
            RAISE EXCEPTION 'a rename names an administrator who is signed in' {REFUSE};
        END IF;
        RETURN NEW;
    END $$
"""

SPEND_GUARD_SQL = f"""
    CREATE FUNCTION public.stepup_grant_spend_guard() RETURNS trigger LANGUAGE plpgsql {SEC} AS $$
    BEGIN
        IF EXISTS (SELECT 1 FROM public.stepup_actor_records r WHERE r.xact = NEW.consumed_txid AND r.at = now()
                   AND r.actor_user_id <> NEW.user_id) THEN
            RAISE EXCEPTION 'the recorded administrator is not the one who gave the passkey (recorded before it)' {REFUSE};
        ELSIF EXISTS (SELECT 1 FROM public.stepup_grants g WHERE g.consumed_txid = NEW.consumed_txid
                      AND g.consumed_at = now() AND g.user_id <> NEW.user_id) THEN
            RAISE EXCEPTION 'this transaction already spent another administrator''s passkey' {REFUSE};
        END IF;
        RETURN NULL;
    END $$
"""

# passkey action -> the row it writes: (table, what the row did, the column that holds the target's id). A None row
# action: every row the guard sees there. The two targets without such a column are in PROVES_SQL.
PROVES = (
    ("application.approve", "user_signups", "approved", "id"),
    ("application.reopen", "user_signups", "submitted", "id"),
    ("application.approve", "application_events", "approve", "signup_id"),
    ("application.reopen", "application_events", "reopen", "signup_id"),
    ("application.invite", "application_events", "invite", "signup_id"),
    ("application.invite", "user_invites", None, "signup_id"),
    ("creator.activate", "creator_status_events", "activate", "streamer_id"),
    ("creator.reactivate", "creator_status_events", "reactivate", "streamer_id"),
    ("creator.owner.transfer", "kyc_enforcement_events", None, "streamer_id"),
    ("kyc.payout_hold.clear", "kyc_payout_holds", None, "user_id"),
    ("agency.application.approve", "agency_application_events", "approve", "application_id"),
    ("agency.owner.invite", "agency_owner_invites", None, "agency_id"),
    ("agency.affiliation.clear", "agency_affiliation_events", "cleared", "affiliation_id"),
    ("agency.affiliation.activate", "agency_affiliation_events", "activated", "affiliation_id"),
    ("agency.affiliation.terminate", "agency_affiliation_events", "terminated", "affiliation_id"),
    ("agency.affiliation.terminate", "agency_termination_requests", "approved", "affiliation_id"),
    ("agency.termination_request.refuse", "agency_termination_requests", "refused", "id"),
    ("agency.close", "agency_status_events", "closed", "agency_id"),
    ("agency.suspend", "agency_status_events", "suspended", "agency_id"),
    ("agency.reinstate", "agency_status_events", "reinstated", "agency_id"),
    ("agency.commission.set", "agency_commission_rates", None, "affiliation_id"),
    ("agency.invoice_threshold.set", "agency_invoice_thresholds", None, "agency_id"),
    ("agency.invoice.decide", "agency_invoice_events", "under_review", "invoice_id"),
    ("agency.invoice.decide", "agency_invoice_events", "approved", "invoice_id"),
    ("agency.invoice.decide", "agency_invoice_events", "rejected", "invoice_id"),
    ("agency.invoice.decide", "agency_invoice_events", "invalidated", "invoice_id"),
    ("agency.invoice.pay", "agency_invoice_events", "paid", "invoice_id"),
    ("agency.invoice.payment.correct", "agency_invoice_events", "payment_corrected", "invoice_id"),
    ("agency.invoice.payment.void", "agency_invoice_events", "payment_voided", "invoice_id"),
    ("agency.verification.record", "agency_payee_verifications", None, "agency_id"),
)
_ROWS = ",\n            ".join("(" + ", ".join(f"'{v}'" if v else "NULL" for v in row) + ")" for row in PROVES)
PROVES_SQL = f"""
    CREATE FUNCTION public.stepup_grant_proves(p_action text, p_target text, p_table text, p_row jsonb)
    RETURNS boolean LANGUAGE sql STABLE {SEC} AS $$
        SELECT EXISTS (SELECT 1 FROM (VALUES {_ROWS}) v (action, tab, did, col)
                       WHERE v.action = p_action AND v.tab = p_table AND p_row ->> v.col = split_part(p_target, ':', 2)
                         AND (v.did IS NULL OR v.did = CASE p_table WHEN 'user_signups' THEN p_row ->> 'review_status'
                              WHEN 'agency_termination_requests' THEN p_row ->> 'state' ELSE p_row ->> 'action' END))
            -- an administrator's invitation has no target yet; closing an agency ends its partnerships
            OR (p_action = 'admin.invite' AND p_table = 'user_invites' AND p_row ->> 'role' = 'admin')
            OR (p_action = 'agency.close' AND p_table = 'agency_affiliation_events' AND p_row ->> 'action' = 'terminated'
                AND EXISTS (SELECT 1 FROM public.agency_affiliations f WHERE f.id = (p_row ->> 'affiliation_id')::uuid
                            AND f.agency_id::text = split_part(p_target, ':', 2)))
    $$
"""
OLD_ACTOR_SQL = _once(_load(HERE.with_name("0117_recorded_administrator.py")).GUARD_SQL,
                      "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
ACTOR_SQL = _once(OLD_ACTOR_SQL, "(array_agg(g.id ORDER BY g.id))[1],",
                  "(array_agg(g.id ORDER BY g.id) FILTER (WHERE public.stepup_grant_proves(\n"
                  "                   g.action, g.target, TG_TABLE_NAME, to_jsonb(NEW))))[1],")

# 0027's guard of applications, as 0037 left it
OLD_SIGNUPS_SQL = _load(HERE.with_name("0037_stepup_sec_a_anchors.py")).nv3_functions()[0]
SIGNUPS_SQL = _once(OLD_SIGNUPS_SQL, "OR NEW.invite_id IS NOT NULL THEN",
                    "OR NEW.invite_id IS NOT NULL\n                   OR NEW.reviewed_by IS NOT NULL "
                    "OR NEW.reviewed_at IS NOT NULL THEN")
SIGNUPS_SQL = _once(SIGNUPS_SQL, "            IF NEW.email IS DISTINCT FROM OLD.email THEN", f"""\
            IF NEW.review_status IS NOT DISTINCT FROM OLD.review_status THEN
                IF (NEW.reviewed_by, NEW.reviewed_at) IS DISTINCT FROM (OLD.reviewed_by, OLD.reviewed_at) THEN
                    RAISE EXCEPTION 'who reviewed an application, and when, never changes afterwards' {REFUSE};
                END IF;
            ELSIF NEW.reviewed_at IS DISTINCT FROM now()
                  OR (CASE WHEN NEW.reviewed_by IS NULL THEN pg_trigger_depth() = 1  -- deeper: 0078's own statement
                           ELSE NOT public.admin_session_hold(NEW.reviewed_by) END) THEN
                RAISE EXCEPTION 'a decision is dated now and names an administrator who is signed in' {REFUSE};
            END IF;
            IF NEW.email IS DISTINCT FROM OLD.email THEN""")


def _named_functions() -> tuple[str, str, str, str]:
    """The newest text of the four functions that take an administrator's name: 0023's two KYC functions, 0045's status
    change and 0038's invitation (0045's helpers render and pick them)."""
    module = _load(HERE.with_name("0045_kyc_witness_suspension_account_revoke.py"))
    kyc = module._render("0023_kyc_enforcement.py", "_hyperchat_0023_for_9025")
    invite = module._render("0038_onboarding_invite_exception.py", "_hyperchat_0038_for_9025")
    return (module._function(kyc, "kyc_revoke_grace"), module._function(kyc, "kyc_restrict_creator"),
            module.functions()["kyc_change_creator_status"], module._function(invite, "onboarding_issue_invite"))


def _kyc_admin(check: str) -> str:
    return f"""            IF session_user IN {API} AND NOT {check} THEN
                RAISE EXCEPTION 'a creator''s KYC restriction names an administrator who is signed in' {REFUSE};
            END IF;
"""


_BEGIN = "        BEGIN\n"
_HOLD = "public.admin_session_hold(p_actor)"
_CREATOR_LOCKED = """            IF NOT FOUND THEN
                RETURN NULL;
            END IF;
"""
_WAS_ACTIVE = "SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active)"
OLD_NAMED_SQL = _named_functions()
REVOKE_SQL = _once(OLD_NAMED_SQL[0], _BEGIN, _BEGIN + isolation_guard("kyc_revoke_grace") + _kyc_admin(_HOLD))
RESTRICT_SQL = _once(OLD_NAMED_SQL[1], _BEGIN,
                     _BEGIN + isolation_guard("kyc_restrict_creator") + _kyc_admin(_present("p_actor")))
RESTRICT_SQL = _once(RESTRICT_SQL, _CREATOR_LOCKED, _CREATOR_LOCKED + _kyc_admin(_HOLD))
STATUS_SQL = _once(OLD_NAMED_SQL[2], "        BEGIN\n            source :=",
                   _BEGIN + isolation_guard("kyc_change_creator_status") + "            source :=")
STATUS_SQL = _once(STATUS_SQL, f"EXISTS ({_WAS_ACTIVE}", _present("p_actor"))
STATUS_SQL = _once(STATUS_SQL, "            BEGIN\n                UPDATE public.streamers", f"""\
            IF NOT {_HOLD} THEN  -- outside the block below: its rollback would release the locks
                RETURN 'not_authorized';
            END IF;
            BEGIN
                UPDATE public.streamers""")
INVITE_SQL = _once(OLD_NAMED_SQL[3], _BEGIN, _BEGIN + isolation_guard("onboarding_issue_invite"))
INVITE_SQL = _once(INVITE_SQL, f"EXISTS (\n                    {_WAS_ACTIVE}", _present("p_actor"))
INVITE_SQL = _once(INVITE_SQL, "            UPDATE public.user_invites SET revoked_at = now()", f"""\
            IF NOT p_automatic AND NOT {_HOLD} THEN
                o_result := 'not_authorized'; RETURN;
            END IF;
            UPDATE public.user_invites SET revoked_at = now()""")
NAMED_SQL = (REVOKE_SQL, RESTRICT_SQL, STATUS_SQL, INVITE_SQL)

TRIGGERS = (
    f"""CREATE TRIGGER application_events_guard BEFORE INSERT ON public.application_events
        FOR EACH ROW WHEN (current_user IN {API}) EXECUTE FUNCTION public.application_events_guard()""",
    f"""CREATE TRIGGER streamer_name_changes_guard BEFORE INSERT ON public.streamer_name_changes
        FOR EACH ROW WHEN (current_user IN {API}) EXECUTE FUNCTION public.streamer_name_changes_guard()""",
    """CREATE TRIGGER stepup_actor_guard AFTER INSERT ON public.streamer_name_changes
        FOR EACH ROW WHEN (NEW.actor_via = 'admin') EXECUTE FUNCTION public.stepup_actor_guard('actor_user_id')""",
    """CREATE TRIGGER stepup_grant_spend_guard AFTER UPDATE OF consumed_at ON public.stepup_grants
        FOR EACH ROW WHEN (OLD.consumed_at IS NULL AND NEW.consumed_at IS NOT NULL)
        EXECUTE FUNCTION public.stepup_grant_spend_guard()""",
)
GUARDS = ("application_events_guard()", "streamer_name_changes_guard()", "stepup_grant_spend_guard()",
          "stepup_grant_proves(text, text, text, jsonb)", "admin_session_hold(uuid)")

# every column of public.users but its id
ACCOUNT_ID_SQL = """
    DO $$
    DECLARE c text;
    BEGIN
        SELECT string_agg(quote_ident(a.attname), ', ' ORDER BY a.attnum) INTO STRICT c FROM pg_attribute a
        WHERE a.attrelid = 'public.users'::regclass AND a.attnum > 0 AND NOT a.attisdropped AND a.attname <> 'id';
        REVOKE INSERT, UPDATE ON public.users FROM hyperchat_auth;
        EXECUTE format('GRANT INSERT (%1$s), UPDATE (%1$s) ON public.users TO hyperchat_auth', c);
    END $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; t text; c text; bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{", ".join(f"'{r}'" for r in (*_ROLES.ALL_RUNTIME, "public"))}] LOOP
            FOREACH t IN ARRAY ARRAY['application_events', 'creator_status_events', 'streamer_name_changes'] LOOP
                IF has_table_privilege(g, 'public.' || t, 'INSERT, UPDATE, DELETE, TRUNCATE') THEN
                    bad := bad || format('%s writes %s', g, t);
                END IF;
                FOR c IN SELECT a.attname FROM pg_attribute a WHERE a.attrelid = ('public.' || t)::regclass
                         AND a.attnum > 0 AND NOT a.attisdropped LOOP
                    IF has_column_privilege(g, 'public.' || t, c, 'INSERT') <> (
                           t = 'application_events' AND g IN {API}
                             AND c = ANY (string_to_array('{EVENT_COLUMNS}', ', '))
                           OR t = 'streamer_name_changes' AND g = 'hyperchat_app'
                             AND c = ANY (string_to_array('{RENAME_COLUMNS}', ', '))) THEN
                        bad := bad || format('%s INSERT %s.%s', g, t, c);
                    END IF;
                END LOOP;
            END LOOP;
            IF has_table_privilege(g, 'public.streamers', 'DELETE') THEN
                bad := bad || format('%s DELETE streamers', g);
            END IF;
            IF has_column_privilege(g, 'public.users', 'id', 'INSERT, UPDATE') THEN
                bad := bad || format('%s chooses an account''s id', g);
            END IF;
            FOREACH t IN ARRAY ARRAY[{", ".join(f"'{f}'" for f in GUARDS)}] LOOP
                IF has_function_privilege(g, 'public.' || t, 'EXECUTE') THEN
                    bad := bad || format('%s EXECUTE %s', g, t);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '{revision} stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute("ALTER TABLE public.stepup_actor_records ADD COLUMN xact xid8")  # then the default: no old row gets one
    op.execute("ALTER TABLE public.stepup_actor_records ALTER COLUMN xact SET DEFAULT pg_current_xact_id()")
    op.execute("CREATE INDEX stepup_actor_records_xact_idx ON public.stepup_actor_records (xact)")
    for sql in (HOLD_SQL, EVENT_GUARD_SQL, RENAME_GUARD_SQL, SPEND_GUARD_SQL, PROVES_SQL):
        op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(f'public.{f}' for f in GUARDS)} FROM {EVERYONE}")
    for sql in (ACTOR_SQL, *TRIGGERS, SIGNUPS_SQL):
        op.execute(sql)
    for sql in NAMED_SQL:
        op.execute(sql)
    op.execute("REVOKE INSERT ON public.creator_status_events FROM hyperchat_app")
    op.execute("REVOKE INSERT ON public.application_events FROM hyperchat_app, hyperchat_auth")
    op.execute(f"GRANT INSERT ({EVENT_COLUMNS}) ON public.application_events TO hyperchat_app, hyperchat_auth")
    op.execute("REVOKE INSERT ON public.streamer_name_changes FROM hyperchat_app")
    op.execute(f"GRANT INSERT ({RENAME_COLUMNS}) ON public.streamer_name_changes TO hyperchat_app")
    op.execute("REVOKE DELETE ON public.streamers FROM hyperchat_app, hyperchat_worker")
    op.execute(ACCOUNT_ID_SQL)
    for table, column in KEPT:
        op.execute(f"ALTER TABLE public.{table} DROP CONSTRAINT {table}_{column}_fkey")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    gone = " OR ".join(f"EXISTS (SELECT 1 FROM public.{t} h WHERE h.{c} IS NOT NULL AND NOT EXISTS "
                       f"(SELECT 1 FROM public.users u WHERE u.id = h.{c}))" for t, c in KEPT)
    op.execute(f"""
        DO $$
        BEGIN
            IF {gone} THEN
                RAISE EXCEPTION 'downgrade of {revision} stopped: a record names a deleted account (nothing was changed); '
                                'the operational rollback is a restore';
            END IF;
        END $$
    """)
    for table, column in KEPT:
        op.execute(f"ALTER TABLE public.{table} ADD CONSTRAINT {table}_{column}_fkey FOREIGN KEY ({column}) "
                   "REFERENCES public.users(id) ON DELETE SET NULL")
    op.execute("REVOKE INSERT, UPDATE ON public.users FROM hyperchat_auth")  # the column rights go with it
    op.execute("GRANT INSERT, UPDATE ON public.users TO hyperchat_auth")
    op.execute("GRANT DELETE ON public.streamers TO hyperchat_app, hyperchat_worker")
    for table, roles in (("streamer_name_changes", "hyperchat_app"),
                         ("application_events", "hyperchat_app, hyperchat_auth")):
        op.execute(f"REVOKE INSERT ON public.{table} FROM {roles}")  # the column rights go with it
        op.execute(f"GRANT INSERT ON public.{table} TO {roles}")
    op.execute("GRANT INSERT ON public.creator_status_events TO hyperchat_app")
    for sql in (OLD_SIGNUPS_SQL, *OLD_NAMED_SQL, OLD_ACTOR_SQL):
        op.execute(sql)
    op.execute("DROP TRIGGER stepup_grant_spend_guard ON public.stepup_grants")
    op.execute("DROP TRIGGER stepup_actor_guard ON public.streamer_name_changes")
    op.execute("DROP TRIGGER streamer_name_changes_guard ON public.streamer_name_changes")
    op.execute("DROP TRIGGER application_events_guard ON public.application_events")
    op.execute(f"DROP FUNCTION {', '.join(f'public.{f}' for f in GUARDS)}")
    op.execute("DROP INDEX public.stepup_actor_records_xact_idx")
    op.execute("ALTER TABLE public.stepup_actor_records DROP COLUMN xact")
