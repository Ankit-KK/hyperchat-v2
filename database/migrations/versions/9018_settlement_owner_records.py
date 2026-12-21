"""Settlement evidence is the recorded owner's, with a passkey (item 8.5, Q-11, owner 2026-12-16). Draft: deployment
needs its own go, and real use waits for the private evidence storage.

Revision ID: 9018 (placeholder for 0124)
Revises: 0122

SHADOW EVIDENCE ONLY, as 0094: nothing here moves money, posts to the ledger or changes a payout figure. This is the part
of 0124 that covers what exists already; the record of an international transfer follows when Q-113 is answered.

* ledger_settlement_import (0094): the passkey must be the recorded owner's (0090's approver; until now any
  administrator's), and it now also names the amount unit: 100 rupees and 100 paise are the same file.
* ledger_settlement_receipt_record: until now a psql entry without a passkey. The same checks, now a definer for the API
  that takes the documents' SHA-256s and needs the owner's passkey on every value it stores. A new amount needs its bank
  reference and at least one document. A reference is unique whatever its case: once over bank_credit and
  hyperchat_control (the Indian bank side), once over partner_received. A Stripe hyperchat_control receipt is still
  refused (arrangement_not_approved). A correction that names another settlement reconciles the old one again too.
* ledger_settlement_documents: which documents a receipt rests on: kind, SHA-256 and file name, never the content.
* ledger_settlement_owner_guard: a file batch, a receipt or a document is refused, whoever writes it (the database owner
  too), unless this transaction spent and claimed the recorded owner's grant for that action. API sync batches are not
  affected. A restore loads its rows before the triggers exist.

Receipts recorded before this migration stay as they are, readable as source 'owner_entry' (no passkey). A missing
reference stays missing. Downgrade refuses while a receipt or document recorded under this migration exists.
"""

import importlib.util
import pathlib
import re

from alembic import op

revision = "9018"
down_revision = "0122"
branch_labels = None
depends_on = None

_HERE = pathlib.Path(__file__).parent


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _previous_actions() -> tuple:
    """The step-up action list of the newest earlier migration that defines one, whatever the chain (0099's rule)."""
    for path in sorted(_HERE.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] < revision and re.search(r"^ACTIONS = ", path.read_text(encoding="utf-8"), re.M):
            return tuple(_load(path).ACTIONS)
    raise RuntimeError("no earlier step-up action list")


_ROLES = _load(_HERE.parent / "runtime_roles.py")
_RECORDS = _load(_HERE / "0094_ledger_settlement_records.py")
_BATCHES = _load(_HERE / "0090_ledger_payout_batches.py")
EVERYONE = _ROLES.everyone()
OLD_ACTIONS = _previous_actions()
ACTION = "ledger.settlement.receipt"
ACTIONS = OLD_ACTIONS + (ACTION,)  # app.stepup.canonical.ACTIONS

SEC = _RECORDS.OWNER_FN
RECEIPTS, DOCUMENTS = "public.ledger_settlement_receipts", "public.ledger_settlement_documents"
OWNER_GRANT = "public.ledger_settlement_owner_grant(text, text, jsonb, text)"
GUARD = "public.ledger_settlement_owner_guard()"
RECEIPT = ("public.ledger_settlement_receipt_record(text, text, text, text, text, bigint, date, text, text, bigint, "
           "jsonb)")
KINDS = ("bank_receipt", "fira", "partner_statement", "other")
MAX_DOCUMENTS = 20

RECEIPT_COLUMNS_SQL = f"""
    ALTER TABLE {RECEIPTS} ADD COLUMN actor_user_id uuid, ADD COLUMN grant_id uuid UNIQUE;  -- no FK, as the batches
    ALTER TABLE {RECEIPTS} DROP CONSTRAINT ledger_settlement_receipts_source_check;
    ALTER TABLE {RECEIPTS} ADD CONSTRAINT ledger_settlement_receipts_source_check
        CHECK (source IN ('owner_entry', 'statement_import', 'owner_passkey'));
    ALTER TABLE {RECEIPTS} ADD CONSTRAINT ledger_settlement_receipts_actor_check
        CHECK ((actor_user_id IS NOT NULL) = (source = 'owner_passkey')
               AND (grant_id IS NOT NULL) = (source = 'owner_passkey'));
    -- NOT VALID: the receipts entered before the passkey stay as they are
    ALTER TABLE {RECEIPTS} ADD CONSTRAINT ledger_settlement_receipts_owner_check
        CHECK (source = 'owner_passkey' AND (amount_minor = 0 OR reference IS NOT NULL)) NOT VALID
"""
DOCUMENTS_SQL = f"""
    CREATE TABLE {DOCUMENTS} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        receipt_id bigint NOT NULL REFERENCES {RECEIPTS} (id),
        kind text NOT NULL CHECK (kind IN ({_RECORDS._Q(KINDS)})),
        sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{{64}}$'),
        name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 255 AND name !~ '[[:cntrl:]/\\\\]'),
        recorded_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (receipt_id, sha256)
    )
"""

# The one place that decides whose passkey counts. The caller has made every check that needs no grant, and rolls back
# on any result but 'ok': the grant stays unspent.
OWNER_GRANT_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_owner_grant(p_action text, p_target text, p_params jsonb, p_anchor text,
                                                         OUT o_result text, OUT o_grant uuid, OUT o_actor uuid)
    LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_owner uuid := ({_BATCHES.POLICY_NOW});
    BEGIN
        IF v_owner IS NULL THEN
            o_result := 'owner_unset'; RETURN;
        ELSIF NOT EXISTS (SELECT 1 FROM public.users u WHERE u.id = v_owner AND u.is_active AND u.role = 'admin') THEN
            o_result := 'owner_inactive'; RETURN;
        END IF;
        o_grant := public.stepup_authorize(p_action, p_target, p_params, p_anchor);
        IF o_grant IS NULL THEN  -- required whatever stepup_enforcement says (0082's rule)
            o_result := 'step_up_required'; RETURN;
        END IF;
        SELECT g.user_id INTO o_actor FROM public.stepup_grants g WHERE g.id = o_grant;
        o_result := CASE WHEN o_actor = v_owner THEN 'ok' ELSE 'not_owner' END;
    END $$
"""


def _import_sql() -> str:
    """0094's body with the owner's grant in place of any administrator's; nothing else changes."""
    sql = _RECORDS.IMPORT_SQL
    start, end = "        -- a grant is required whatever", "        SELECT min((x.e ->> 'occurred_at')"
    assert sql.count(start) == sql.count(end) == 1 and sql.count("CREATE FUNCTION ") == 1
    block = f"""        SELECT a.o_result, a.o_grant, a.o_actor INTO v_check, v_grant, v_actor
        FROM public.ledger_settlement_owner_grant('{_RECORDS.ACTION}', 'settlement-file:' || p_sha256,
            jsonb_build_object('provider', p_provider, 'rows', v_n::text, 'sha256', p_sha256, 'amount_unit', p_unit),
            'ledger_settlement_batches.import') a;
        IF v_check <> 'ok' THEN
            RETURN jsonb_build_object('result', v_check);  -- the caller rolls back: the grant stays unspent
        END IF;
"""
    return (sql[:sql.index(start)] + block + sql[sql.index(end):]).replace("CREATE FUNCTION ",
                                                                            "CREATE OR REPLACE FUNCTION ")


IMPORT_SQL = _import_sql()

# app.routers.ledger_settlements.documents_sha256 builds the same hash
DOCUMENTS_HASH = """encode(sha256(convert_to('documents-1' || E'\\n' || (
            SELECT string_agg(q.line, E'\\n' ORDER BY q.line COLLATE "C")
            FROM (SELECT concat_ws('|', d ->> 'kind', d ->> 'sha256', d ->> 'name') AS line
                  FROM jsonb_array_elements(v_docs) x (d)) q), 'UTF8')), 'hex')"""

RECEIPT_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_receipt_record(
        p_provider text, p_stage text, p_settlement_ref text, p_reference text, p_currency text, p_amount bigint,
        p_received_on date, p_last4 text, p_note text, p_supersedes bigint, p_documents jsonb)
    RETURNS jsonb LANGUAGE plpgsql {_RECORDS.DEFINER} AS $$
    DECLARE v_note text := nullif(btrim(p_note), ''); v_docs jsonb := COALESCE(p_documents, '[]'::jsonb);
            v_prev {RECEIPTS}; v_sha text; v_result text; v_grant uuid; v_actor uuid; v_id bigint; v_recon integer;
    BEGIN
        IF p_provider IS NULL OR p_stage IS NULL
           OR NOT ((p_provider = 'razorpay' AND p_stage = 'bank_credit')
                   OR (p_provider = 'stripe' AND p_stage IN ('partner_received', 'hyperchat_control')))
           OR p_currency IS NULL OR p_currency !~ '^[A-Z]{{3}}$'
           OR p_amount IS NULL OR p_amount NOT BETWEEN 0 AND 9999999999999
           OR p_received_on IS NULL OR p_received_on > current_date + 1 OR p_received_on < DATE '2020-01-01'
           OR (p_settlement_ref IS NOT NULL AND p_settlement_ref !~ '^[A-Za-z0-9_]{{1,80}}$')
           OR (p_reference IS NOT NULL AND p_reference !~ '^[A-Za-z0-9_/.-]{{1,64}}$')
           OR (p_last4 IS NOT NULL AND p_last4 !~ '^[0-9]{{4}}$')
           OR (v_note IS NOT NULL AND (char_length(v_note) > 500 OR v_note ~ '[[:cntrl:]]'))
           OR (p_amount = 0 AND p_supersedes IS NULL)
           OR (p_amount > 0 AND p_reference IS NULL)
           OR jsonb_typeof(v_docs) <> 'array' THEN
            RETURN jsonb_build_object('result', 'bad_request');
        END IF;
        -- a withdrawal (amount 0) may name documents, a new amount rests on at least one
        IF jsonb_array_length(v_docs) > {MAX_DOCUMENTS} OR (p_amount > 0 AND jsonb_array_length(v_docs) = 0)
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(v_docs) x (d) WHERE CASE
                WHEN jsonb_typeof(d) <> 'object' THEN true
                ELSE (d - ARRAY['kind', 'sha256', 'name'] = '{{}}'::jsonb
                      AND jsonb_typeof(d -> 'sha256') = 'string' AND jsonb_typeof(d -> 'name') = 'string'
                      AND d ->> 'kind' IN ({_RECORDS._Q(KINDS)}) AND d ->> 'sha256' ~ '^[0-9a-f]{{64}}$'
                      AND char_length(d ->> 'name') BETWEEN 1 AND 255
                      AND d ->> 'name' !~ '[[:cntrl:]/\\\\]') IS NOT TRUE END)
           OR (SELECT count(DISTINCT d ->> 'sha256') FROM jsonb_array_elements(v_docs) x (d) WHERE
               jsonb_typeof(d) = 'object') <> jsonb_array_length(v_docs) THEN
            RETURN jsonb_build_object('result', 'bad_request');
        END IF;
        IF p_provider = 'stripe' AND p_stage = 'hyperchat_control' THEN
            RETURN jsonb_build_object('result', 'arrangement_not_approved');
        END IF;
        PERFORM {_RECORDS.LOCK};
        IF p_supersedes IS NOT NULL THEN
            SELECT * INTO v_prev FROM {RECEIPTS} WHERE id = p_supersedes;
            IF NOT FOUND THEN
                RETURN jsonb_build_object('result', 'not_found');
            ELSIF v_prev.provider <> p_provider OR v_prev.stage <> p_stage THEN
                RETURN jsonb_build_object('result', 'bad_request');
            ELSIF EXISTS (SELECT 1 FROM {RECEIPTS} WHERE supersedes_id = p_supersedes) THEN
                RETURN jsonb_build_object('result', 'already_superseded');
            END IF;
        END IF;
        IF p_amount > 0 AND EXISTS (
               SELECT 1 FROM {RECEIPTS} c WHERE upper(c.reference) = upper(p_reference)
               AND (c.stage = 'partner_received') = (p_stage = 'partner_received')  -- another bank's own list
               AND c.amount_minor > 0 AND c.id IS DISTINCT FROM p_supersedes
               AND NOT EXISTS (SELECT 1 FROM {RECEIPTS} x WHERE x.supersedes_id = c.id)) THEN
            RETURN jsonb_build_object('result', 'duplicate_reference');  -- one bank reference, one receipt
        END IF;
        IF jsonb_array_length(v_docs) > 0 THEN
            v_sha := {DOCUMENTS_HASH};
        END IF;
        SELECT a.o_result, a.o_grant, a.o_actor INTO v_result, v_grant, v_actor
        FROM public.ledger_settlement_owner_grant('{ACTION}',
            CASE WHEN p_amount = 0 THEN 'settlement-receipt-withdraw:' || p_supersedes
                 ELSE 'settlement-receipt:' || v_sha END,
            jsonb_build_object('provider', p_provider, 'stage', p_stage, 'settlement_ref', p_settlement_ref,
                'reference', p_reference, 'currency', p_currency, 'amount_minor', p_amount,
                'received_on', to_char(p_received_on, 'YYYY-MM-DD'), 'bank_last4', p_last4, 'note', v_note,
                'supersedes', p_supersedes, 'documents_sha256', v_sha),
            'ledger_settlement_receipts.insert') a;
        IF v_result <> 'ok' THEN
            RETURN jsonb_build_object('result', v_result);  -- the caller rolls back: the grant stays unspent
        END IF;
        INSERT INTO {RECEIPTS} (provider, stage, settlement_ref, reference, currency, amount_minor, received_on,
                                bank_last4, source, note, supersedes_id, actor_user_id, grant_id)
        VALUES (p_provider, p_stage, p_settlement_ref, p_reference, p_currency, p_amount, p_received_on, p_last4,
                'owner_passkey', v_note, p_supersedes, v_actor, v_grant)
        RETURNING id INTO v_id;
        INSERT INTO {DOCUMENTS} (receipt_id, kind, sha256, name)
        SELECT v_id, d ->> 'kind', d ->> 'sha256', d ->> 'name'
        FROM jsonb_array_elements(v_docs) WITH ORDINALITY x (d, n) ORDER BY n;
        v_recon := public.ledger_settlement_reconcile(p_provider, p_settlement_ref);
        IF v_prev.settlement_ref <> p_settlement_ref THEN  -- the settlement the earlier receipt named has lost it
            v_recon := v_recon + public.ledger_settlement_reconcile(p_provider, v_prev.settlement_ref);
        END IF;
        RETURN jsonb_build_object('result', 'recorded', 'receipt_id', v_id, 'reconciliations_written', v_recon);
    END $$
"""

RECEIPTS_LIST_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_receipts_list()
    RETURNS TABLE (o_id bigint, o_provider text, o_stage text, o_settlement_ref text, o_reference text, o_currency text,
                   o_amount_minor bigint, o_received_on date, o_last4 text, o_source text, o_note text,
                   o_supersedes_id bigint, o_current boolean, o_entered_at timestamptz, o_documents jsonb)
    LANGUAGE sql STABLE {_RECORDS.DEFINER} AS $$
        SELECT c.id, c.provider, c.stage, c.settlement_ref, c.reference, c.currency::text, c.amount_minor, c.received_on,
               c.bank_last4, c.source, c.note, c.supersedes_id,
               (c.amount_minor > 0 AND NOT EXISTS (SELECT 1 FROM {RECEIPTS} x WHERE x.supersedes_id = c.id)),
               c.entered_at,
               COALESCE((SELECT jsonb_agg(jsonb_build_object('kind', d.kind, 'sha256', d.sha256, 'name', d.name)
                                          ORDER BY d.id) FROM {DOCUMENTS} d WHERE d.receipt_id = c.id), '[]'::jsonb)
        FROM {RECEIPTS} c ORDER BY c.id DESC LIMIT 1000
    $$
"""

GUARD_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_owner_guard() RETURNS trigger LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_row jsonb := to_jsonb(NEW); v_action text := '{ACTION}'; v_grant uuid; v_actor uuid;
    BEGIN
        -- decided here, not by a WHEN or trigger arguments: the verifier pins this body and refuses both on a trigger
        IF TG_TABLE_NAME = 'ledger_settlement_batches' THEN
            IF v_row ->> 'source' <> 'file' THEN
                RETURN NEW;
            END IF;
            v_action := '{_RECORDS.ACTION}';
            v_grant := (v_row ->> 'grant_id')::uuid;
            v_actor := (v_row ->> 'imported_by')::uuid;
        ELSIF TG_TABLE_NAME = 'ledger_settlement_documents' THEN
            SELECT r.grant_id, r.actor_user_id INTO v_grant, v_actor FROM {RECEIPTS} r
            WHERE r.id = (v_row ->> 'receipt_id')::bigint;
        ELSE
            v_grant := (v_row ->> 'grant_id')::uuid;
            v_actor := (v_row ->> 'actor_user_id')::uuid;
        END IF;
        -- id and time of the transaction both: a restored database reuses transaction ids (0117)
        IF NOT EXISTS (SELECT 1 FROM public.stepup_grants g
                       WHERE g.id = v_grant AND g.action = v_action AND g.user_id = v_actor
                         AND g.user_id = ({_BATCHES.POLICY_NOW}) AND g.claimed_at IS NOT NULL
                         AND g.consumed_txid = pg_current_xact_id_if_assigned() AND g.consumed_at = now()) THEN
            RAISE EXCEPTION 'settlement evidence needs the passkey of the recorded owner (%)', TG_TABLE_NAME
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END $$
"""
GUARDED = ("ledger_settlement_batches", "ledger_settlement_receipts", "ledger_settlement_documents")

_TABLES = ("ledger_settlement_receipts", "ledger_settlement_documents")
_CLOSED, _OPEN = (OWNER_GRANT, GUARD), (_RECORDS.IMPORT, RECEIPT, _RECORDS.RECEIPTS_LIST)
SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; f text; t text; bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_RECORDS._Q((*_ROLES.ALL_RUNTIME, "public"))}] LOOP
            FOREACH t IN ARRAY ARRAY[{_RECORDS._Q(_TABLES)}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p) <> (g = 'hyperchat_readonly' AND p = 'SELECT') THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{_RECORDS._Q((*_CLOSED, *_OPEN))}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app' AND f IN ({_RECORDS._Q(_OPEN)})) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '{revision} stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute("ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check CHECK (action IN ("
               + _RECORDS._Q(actions) + f")){'' if valid else ' NOT VALID'}")


def upgrade() -> None:
    _action_check(ACTIONS)
    op.execute(RECEIPT_COLUMNS_SQL)
    op.execute(DOCUMENTS_SQL)
    op.execute(f"CREATE TRIGGER ledger_settlement_documents_append_only BEFORE UPDATE OR DELETE ON {DOCUMENTS} "
               "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(f"CREATE TRIGGER ledger_settlement_documents_append_only_truncate BEFORE TRUNCATE ON {DOCUMENTS} "
               "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(f"REVOKE ALL ON {DOCUMENTS} FROM {EVERYONE}")  # 0007's default privileges
    op.execute(f"REVOKE ALL ON SEQUENCE {DOCUMENTS}_id_seq FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON {DOCUMENTS} TO hyperchat_readonly")
    op.execute(f"DROP FUNCTION {_RECORDS.RECEIPT}, {_RECORDS.RECEIPTS_LIST}")
    for sql in (OWNER_GRANT_SQL, IMPORT_SQL, RECEIPT_SQL, RECEIPTS_LIST_SQL, GUARD_SQL):
        op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {OWNER_GRANT}, {GUARD}, {RECEIPT}, {_RECORDS.RECEIPTS_LIST} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RECEIPT}, {_RECORDS.RECEIPTS_LIST} TO hyperchat_app")
    for table in GUARDED:
        op.execute(f"CREATE TRIGGER {table}_owner_guard BEFORE INSERT ON public.{table} FOR EACH ROW "
                   f"EXECUTE FUNCTION {GUARD}")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {RECEIPTS} WHERE source = 'owner_passkey') OR EXISTS (SELECT 1 FROM {DOCUMENTS}) THEN
                RAISE EXCEPTION 'downgrade of {revision} refused: receipts of the recorded owner exist (rollback of a '
                                'deployed ledger is a restore)';
            END IF;
        END $$
    """)
    for table in GUARDED:
        op.execute(f"DROP TRIGGER {table}_owner_guard ON public.{table}")
    op.execute(f"DROP FUNCTION {GUARD}, {RECEIPT}, {_RECORDS.RECEIPTS_LIST}")
    op.execute(f"DROP TABLE {DOCUMENTS}")
    op.execute(f"ALTER TABLE {RECEIPTS} DROP CONSTRAINT ledger_settlement_receipts_owner_check, "
               "DROP CONSTRAINT ledger_settlement_receipts_actor_check, "
               "DROP CONSTRAINT ledger_settlement_receipts_source_check, "
               "DROP COLUMN actor_user_id, DROP COLUMN grant_id, "
               "ADD CONSTRAINT ledger_settlement_receipts_source_check "
               "CHECK (source IN ('owner_entry', 'statement_import'))")
    op.execute(_RECORDS.IMPORT_SQL.replace("CREATE FUNCTION ", "CREATE OR REPLACE FUNCTION "))  # keeps its grants
    op.execute(f"DROP FUNCTION {OWNER_GRANT}")
    op.execute(_RECORDS.RECEIPT_SQL)
    op.execute(_RECORDS.RECEIPTS_LIST_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {_RECORDS.RECEIPT}, {_RECORDS.RECEIPTS_LIST} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_RECORDS.RECEIPTS_LIST} TO hyperchat_app")
    _action_check(OLD_ACTIONS, valid=False)  # challenges already issued for the action stay as history (0113)
