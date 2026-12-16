"""The admin history is completed (18.11, Q-75; owner approval 2026-12-15 with additions): account changes get a record
with the administrator, "who" outlives a deleted account, and the closed history tables are listed without their content.
Draft: deployment needs its own go.

Revision ID: 0114
Revises: 0113  (TEMPORARY down_revision 0099: 0100-0113 are not on main yet; the real parent is set once, at its turn)

* admin_account_events: append-only, one row per account change. Ids, codes, counts and times only; the old and new value
  only of the role and the active status. The actor has no foreign key: the record outlives the account. Its first row,
  'recording_started', is the date from which the area is complete; earlier changes are only in the server log.
* admin_account_record(...): the only writer (hyperchat_app, hyperchat_auth), called in the transaction of the change, so
  neither exists without the other. With a step-up grant spent in this transaction for exactly this action and subject the
  actor is the grant's user and the caller's is ignored. Without one the caller must name a live session of an active
  administrator, and the row says 'session': a taken-over API could still name another signed-in administrator.
* An administrator's Google account (Q-81): unlinking it happens only with an email change and is recorded with that
  change's administrator. Linking happens only through the operator's command (0026 refuses every API role); a trigger
  records it without a name ('operator'). Links made before this migration are copied from stepup_events with their time.
  Never an address, a Google id or a token.
* admin_closed_history(since, until): when and by whom something was recorded in the tables hyperchat_app may not read.
  An action code, the administrator or 'operator', and for a fee change the creator. Never an amount, a payment id, a
  reason, a file name, a KYC decision or an account. The database enforces it (Q-80, Q-87): the function belongs to
  hyperchat_history (NOLOGIN, deploy/postgres/roles.sql), which may SELECT exactly the columns named here and nothing
  else, so even a changed body could read no amount. hyperchat_app gets EXECUTE only; the tables stay closed to it.
  roles.sql runs before this migration: without the role or its one membership the upgrade stops, changing nothing.
* Nine columns that name a person lose ON DELETE SET NULL and keep the id, as the newer tables already do: seven history
  tables, who invited an account, and who lifted a donor ban (no other record names them). What was already emptied
  stays unknown.

No automatic deletion. Downgrade refuses (changing nothing) while a change is recorded or a history names a deleted account.
"""

import importlib.util
import pathlib
import re

from alembic import op

revision = "0114"
down_revision = "0099"  # TEMPORARY: 0113 at its turn (see above)
branch_labels = None
depends_on = None


def _everyone() -> str:
    path = pathlib.Path(__file__).resolve().parents[1] / "runtime_roles.py"
    spec = importlib.util.spec_from_file_location("_hyperchat_runtime_roles_for_0114", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.everyone()


EVERYONE = _everyone()
REFUSE = "USING ERRCODE = 'insufficient_privilege'"
SEC = "SECURITY DEFINER SET search_path = pg_catalog, pg_temp"
EVENTS = "public.admin_account_events"
STARTED = "recording_started"
LINKED = "google_account_linked"  # written by the trigger only: the operator's command
# action -> (subject type, the step-up action that may prove it, the grant's target; NULL: no grant exists for it)
CHANGES = {
    "account_changed": ("account", "admin.user.change", "'user:' || p_subject"),
    "account_email_changed": ("account", "admin.user.email", "'user:' || p_subject"),
    "google_account_unlinked": ("account", "admin.user.email", "'user:' || p_subject"),  # the email change's 2nd row
    "sessions_ended": ("account", None, "NULL"),
    "invitation_withdrawn": ("invitation", None, "NULL"),
    "creator_created": ("creator", "creator.create", "'creator:new'"),
    "creator_owner_assigned": ("creator", "creator.owner.assign", "'creator:' || p_subject"),
    "creator_owner_transferred": ("creator", "creator.owner.transfer", "'creator:' || p_subject"),
    "creator_owner_removed": ("creator", "creator.owner.transfer", "'creator:' || p_subject"),  # the transfer's 2nd row
    "soundboard_access_changed": ("creator", "creator.soundboard", "'creator:' || p_subject"),
    "partner_key_created": ("partner_key", "partner_key.create", "'partner_key'"),
    "partner_key_withdrawn": ("partner_key", None, "NULL"),
}
RECORD = "public.admin_account_record(text, uuid, uuid, uuid, uuid, text[], text, text, boolean, boolean, integer)"
LINK_RECORD = "public.admin_google_link_record()"
CLOSED = "public.admin_closed_history(timestamptz, timestamptz)"
READER = "hyperchat_history"
KEPT_ACTORS = (("creator_status_events", "actor_user_id"), ("application_events", "actor_user_id"),
               ("kyc_events", "actor_user_id"), ("moderation_actions", "actor_user_id"),
               ("agency_application_events", "actor_user_id"), ("agency_affiliation_events", "actor_user_id"),
               ("agency_owner_invites", "invited_by"), ("user_invites", "invited_by"),
               ("banned_donors", "unbanned_by_user_id"))


def _codes(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _case(column: int) -> str:
    return "CASE p_action " + " ".join(
        f"WHEN '{action}' THEN " + (row[column] if column == 2 else f"'{row[column]}'" if row[column] else "NULL")
        for action, row in CHANGES.items()) + " END"


TABLE_SQL = f"""
    CREATE TABLE {EVENTS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        action text NOT NULL CHECK (action IN ({_codes((STARTED, LINKED, *CHANGES))})),
        actor_user_id uuid,  -- no FK: the record keeps the administrator after the account is deleted
        proof text CHECK (proof IN ('passkey', 'session', 'operator')),
        grant_id uuid,
        subject_type text CHECK (subject_type IN ({_codes(dict.fromkeys(r[0] for r in CHANGES.values()))})),
        subject_id uuid,
        related_id uuid,  -- the linked creator, the new or the previous owner
        changed_fields text[] CHECK (changed_fields <@ ARRAY['role', 'is_active', 'streamer_id']
                                     AND cardinality(changed_fields) > 0),
        old_role text CHECK (old_role IN ('streamer', 'admin', 'user')),
        new_role text CHECK (new_role IN ('streamer', 'admin', 'user')),
        old_active boolean,
        new_active boolean,
        sessions_ended integer CHECK (sessions_ended >= 0),
        created_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT admin_account_events_who CHECK (CASE WHEN action = '{STARTED}'
            THEN num_nonnulls(actor_user_id, proof, grant_id, subject_type, subject_id, related_id, sessions_ended) = 0
            ELSE num_nulls(proof, subject_type, subject_id) = 0
                 AND (proof = 'operator') = (action = '{LINKED}') AND (proof = 'operator') = (actor_user_id IS NULL)
                 AND (proof = 'passkey') = (grant_id IS NOT NULL) END),
        CONSTRAINT admin_account_events_values CHECK (CASE WHEN action = 'account_changed'
            THEN changed_fields IS NOT NULL
                 AND ('role' = ANY (changed_fields)) = (num_nonnulls(old_role, new_role) = 2)
                 AND ('is_active' = ANY (changed_fields)) = (num_nonnulls(old_active, new_active) = 2)
            ELSE num_nonnulls(changed_fields, old_role, new_role, old_active, new_active) = 0 END)
    )
"""

RECORD_SQL = f"""
    CREATE FUNCTION public.admin_account_record(p_action text, p_user uuid, p_session uuid, p_subject uuid,
        p_related uuid, p_fields text[], p_old_role text, p_new_role text, p_old_active boolean, p_new_active boolean,
        p_sessions integer)
    RETURNS uuid LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_grant uuid; v_actor uuid; v_id uuid;
    BEGIN
        -- every grant is spent by the stepup_consume of this transaction, which checked the administrator and the session
        SELECT g.id, g.user_id INTO v_grant, v_actor FROM public.stepup_grants g
        WHERE g.consumed_txid = pg_current_xact_id_if_assigned() AND g.action = {_case(1)}
          AND g.target = {_case(2)}
        ORDER BY g.consumed_at, g.id LIMIT 1;
        IF NOT FOUND THEN
            IF EXISTS (SELECT 1 FROM public.stepup_grants g WHERE g.consumed_txid = pg_current_xact_id_if_assigned()) THEN
                RAISE EXCEPTION 'the step-up grant of this transaction is for another action' {REFUSE};
            END IF;
            SELECT u.id INTO v_actor FROM public.sessions s JOIN public.users u ON u.id = s.user_id
            WHERE s.id = p_session AND u.id = p_user AND u.role = 'admin' AND u.is_active
              AND s.idle_expires_at > now() AND s.absolute_expires_at > now()
              AND (s.revoked_at IS NULL OR s.revoked_at = now());  -- now(): ended by this very transaction (one's own)
            IF NOT FOUND THEN
                RAISE EXCEPTION 'an account change needs a live session of an active administrator' {REFUSE};
            END IF;
        END IF;
        INSERT INTO {EVENTS} (action, actor_user_id, proof, grant_id, subject_type, subject_id, related_id,
                              changed_fields, old_role, new_role, old_active, new_active, sessions_ended)
        VALUES (p_action, v_actor, CASE WHEN v_grant IS NULL THEN 'session' ELSE 'passkey' END, v_grant, {_case(0)},
                p_subject, p_related, p_fields, p_old_role, p_new_role, p_old_active, p_new_active, p_sessions)
        RETURNING id INTO v_id;
        RETURN v_id;
    END $$
"""

# As the caller: no API role can reach it for an administrator (0026's guard comes first), nor write the table.
LINKED_SQL = f"""
    CREATE FUNCTION public.admin_google_link_record() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF EXISTS (SELECT 1 FROM public.users u WHERE u.id = NEW.user_id AND u.role = 'admin') THEN
            INSERT INTO {EVENTS} (action, proof, subject_type, subject_id)
            VALUES ('{LINKED}', 'operator', 'account', NEW.user_id);
        END IF;
        RETURN NULL;
    END $$
"""

# (table, time, action code, administrator or None, the type when there is no administrator, creator or None, where)
CLOSED_SOURCES = (
    ("payment_refund_confirmations", "created_at", "'refund_confirmed'", "actor_user_id", "operator", None, "true"),
    ("ledger_settlement_batches", "imported_at", "'settlement_imported'", "imported_by", "automatic", None, "true"),
    ("ledger_settlement_receipts", "entered_at", "'settlement_receipt_recorded'", None, "operator", None, "true"),
    ("ledger_settlement_sync_requests", "requested_at", "'settlement_sync_requested'", "requested_by", "operator", None,
     "true"),
    ("ledger_payout_rules", "recorded_at", "'payout_rule_recorded'", None, "operator", None, "true"),
    ("ledger_creator_rates", "recorded_at", "'creator_fee_changed'", "actor_user_id", "operator", "streamer_id", "true"),
    ("payment_recovery_events", "created_at", "'payment_recovery_run'", None, "operator", None, "true"),
    ("payment_security_events", "created_at", "'payment_security_changed'", None, "operator", None, "true"),
    ("payment_evidence_mismatch_resolutions", "resolved_at", "'payment_evidence_resolved'", None, "operator", None, "true"),
    ("stripe_reconciler_resolutions", "resolved_at", "'stripe_finding_resolved'", None, "operator", None, "true"),
    ("kyc_identity_match_resolutions", "created_at", "'identity_match_decided'", "reviewer_user_id", "operator", None,
     "true"),
    ("onboarding_settings_events", "created_at",
     "CASE WHEN t.auto_activation THEN 'auto_activation_on' ELSE 'auto_activation_off' END", None, "operator", None, "true"),
    ("stepup_events", "at", "CASE t.event WHEN 'credential_approved' THEN 'passkey_approved' WHEN 'credential_revoked' "
     "THEN 'passkey_withdrawn' WHEN 'admin_recovered' THEN 'administrator_recovered' ELSE 'passkey_enforcement_changed' END",
     None, "operator", None,
     "t.event IN ('credential_approved', 'credential_revoked', 'admin_recovered', 'enforcement_changed')"),
)


def _closed(table, at, action, actor, otherwise, creator, where) -> str:
    who = f"t.{actor}" if actor else "NULL::uuid"
    return (f"SELECT t.{at}, {action}, {who}, CASE WHEN {who} IS NULL THEN '{otherwise}' ELSE 'account' END, "
            f"{f't.{creator}' if creator else 'NULL::uuid'} FROM public.{table} t "
            f"WHERE t.{at} >= p_since AND t.{at} < p_until AND {where}")


CLOSED_SQL = f"""
    CREATE FUNCTION public.admin_closed_history(p_since timestamptz, p_until timestamptz)
    RETURNS TABLE (created_at timestamptz, action text, actor_user_id uuid, actor_type text, creator_id uuid)
    LANGUAGE sql STABLE {SEC} AS $$
        {" UNION ALL ".join(_closed(*source) for source in CLOSED_SOURCES)}
    $$
"""
# table -> exactly the columns the function reads
CLOSED_COLUMNS = {source[0]: sorted(set(re.findall(r"\bt\.(\w+)", _closed(*source)))) for source in CLOSED_SOURCES}


def _create_closed() -> None:
    """Created by the reader itself: an owner change would need the same CREATE, and only the owner's REVOKE takes
    EXECUTE from PUBLIC. CREATE on the schema lasts for these statements only."""
    op.execute(f"GRANT USAGE ON SCHEMA public TO {READER}")
    for table, columns in CLOSED_COLUMNS.items():
        op.execute(f"GRANT SELECT ({', '.join(columns)}) ON public.{table} TO {READER}")
    op.execute(f"GRANT CREATE ON SCHEMA public TO {READER}")
    op.execute(f"SET LOCAL ROLE {READER}")
    op.execute(CLOSED_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {CLOSED} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {CLOSED} TO hyperchat_app")
    op.execute("SET LOCAL ROLE hyperchat_owner")  # what env.py set; never RESET (that is the migrator)
    op.execute(f"REVOKE CREATE ON SCHEMA public FROM {READER}")


def upgrade() -> None:
    op.execute(TABLE_SQL)
    op.execute(f"INSERT INTO {EVENTS} (action) VALUES ('{STARTED}')")
    op.execute(f"INSERT INTO {EVENTS} (action, proof, subject_type, subject_id, created_at) SELECT '{LINKED}', 'operator', "
               "'account', e.user_id, e.at FROM public.stepup_events e WHERE e.event = 'identity_linked' "
               "AND e.user_id IS NOT NULL")
    op.execute(f"CREATE INDEX admin_account_events_created_idx ON {EVENTS} (created_at)")
    op.execute(f"CREATE TRIGGER admin_account_events_append_only BEFORE UPDATE OR DELETE ON {EVENTS} "
               "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(f"CREATE TRIGGER admin_account_events_append_only_truncate BEFORE TRUNCATE ON {EVENTS} "
               "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(RECORD_SQL)
    _create_closed()
    op.execute(LINKED_SQL)
    op.execute("CREATE TRIGGER admin_google_link_record AFTER INSERT ON public.user_identities "
               "FOR EACH ROW EXECUTE FUNCTION public.admin_google_link_record()")
    for table, column in KEPT_ACTORS:
        op.execute(f"ALTER TABLE public.{table} DROP CONSTRAINT {table}_{column}_fkey")
    op.execute(f"REVOKE ALL ON {EVENTS} FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON {EVENTS} TO hyperchat_app, hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {RECORD}, {LINK_RECORD} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RECORD} TO hyperchat_app, hyperchat_auth")


def downgrade() -> None:
    gone = " OR ".join(f"EXISTS (SELECT 1 FROM public.{t} h WHERE h.{c} IS NOT NULL AND NOT EXISTS "
                       f"(SELECT 1 FROM public.users u WHERE u.id = h.{c}))" for t, c in KEPT_ACTORS)
    op.execute(f"""
        DO $$
        BEGIN
            -- a row older than the first one was only copied from stepup_events
            IF EXISTS (SELECT 1 FROM {EVENTS} WHERE action <> '{STARTED}' AND created_at >=
                       (SELECT s.created_at FROM {EVENTS} s WHERE s.action = '{STARTED}')) OR {gone} THEN
                RAISE EXCEPTION 'downgrade of 0114 stopped: account changes are recorded or a history names a deleted '
                                'account (nothing was changed); the operational rollback is a restore';
            END IF;
        END $$
    """)
    for table, column in KEPT_ACTORS:
        op.execute(f"ALTER TABLE public.{table} ADD CONSTRAINT {table}_{column}_fkey FOREIGN KEY ({column}) "
                   "REFERENCES public.users(id) ON DELETE SET NULL")
    op.execute("DROP TRIGGER admin_google_link_record ON public.user_identities")
    op.execute(f"DROP FUNCTION {RECORD}, {LINK_RECORD}")
    op.execute(f"SET LOCAL ROLE {READER}")
    op.execute(f"DROP FUNCTION {CLOSED}")
    op.execute("SET LOCAL ROLE hyperchat_owner")
    for table, columns in CLOSED_COLUMNS.items():
        op.execute(f"REVOKE SELECT ({', '.join(columns)}) ON public.{table} FROM {READER}")
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {READER}")  # the role then holds nothing here
    op.execute(f"DROP TABLE {EVENTS}")
