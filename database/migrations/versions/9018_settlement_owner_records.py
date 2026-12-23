"""Settlement evidence is the recorded owner's, with a passkey (item 8.5, Q-11, owner 2026-12-16). Draft: deployment
needs its own go, and real use waits for the private evidence storage.

Revision ID: 9018 (placeholder for 0124)
Revises: 0122

SHADOW EVIDENCE ONLY, as 0094: nothing here moves money, posts to the ledger or changes a payout figure.

* ledger_settlement_import (0094): the passkey must be the recorded owner's (0090's approver; until now any
  administrator's), and it now also names the amount unit: 100 rupees and 100 paise are the same file. A file never
  replaces a line state the provider's API reported (SR-A3-6: an older file could lift a hold): it does not say when it
  was exported, so it counts as older.
* ledger_settlement_preview (0122's text, its session check included) follows the same rule, so it no longer promises a
  class the import will not give.
* ledger_settlement_receipt_record: until now a psql entry without a passkey. The same checks, now a definer for the API
  that takes the documents' SHA-256s and needs the owner's passkey on every value it stores. A new amount needs its bank
  reference and at least one document. A reference is unique whatever its case: once over bank_credit and
  hyperchat_control (the Indian bank side), once over partner_received. A Stripe hyperchat_control receipt is still
  refused (arrangement_not_approved). A correction that names another settlement reconciles the old one again too.
* ledger_settlement_documents: which documents a receipt rests on: kind, SHA-256 and file name, never the content.
* ledger_settlement_owner_guard: a file batch, a receipt, a transfer or a document is refused, whoever writes it (the
  database owner too), unless this transaction spent and claimed the recorded owner's grant for that action. API sync
  batches are not affected. A restore loads its rows before the triggers exist.
* The record of an international transfer (Q-113, Q-114, Q-116; gate P-14): ledger_settlement_transfers with the payouts
  it covers, wholly or in part, its evidenced deductions and what the partner kept. IT IS CLOSED: the CHECK (false)
  ledger_settlement_transfers_arrangement_check refuses every row for every role, the recorded owner with a passkey
  included, and every other transfer table needs a transfer row. No switch opens it; a later migration may, after P-14.
  Behind the block, partial and combined transfers, deductions and kept money are each refused for want of approved
  accounting rules. Unknown stays NULL, a difference is refused, never booked. What the partner kept is unclassified:
  ledger_settlement_retention_classes has no function and no passkey action. No payout, FX or reconciliation function
  reads these tables and recording calls none of them.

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
_SHARES = _load(_HERE / "0122_ledger_fx_final_shares.py")
EVERYONE = _ROLES.everyone()
OLD_ACTIONS = _previous_actions()
ACTION = "ledger.settlement.receipt"
TRANSFER_ACTION = "ledger.settlement.transfer"
ACTIONS = OLD_ACTIONS + (ACTION, TRANSFER_ACTION)  # app.stepup.canonical.ACTIONS

SEC = _RECORDS.OWNER_FN
RECEIPTS, DOCUMENTS = "public.ledger_settlement_receipts", "public.ledger_settlement_documents"
OWNER_GRANT = "public.ledger_settlement_owner_grant(text, text, jsonb, text)"
GUARD = "public.ledger_settlement_owner_guard()"
RECEIPT = ("public.ledger_settlement_receipt_record(text, text, text, text, text, bigint, date, text, text, bigint, "
           "jsonb)")
TRANSFERS, PAYOUTS, RETENTIONS, CLASSES, DEDUCTIONS = (f"public.ledger_settlement_{t}" for t in (
    "transfers", "transfer_payouts", "transfer_retentions", "retention_classes", "transfer_deductions"))
TRANSFER_CHECK = "public.ledger_settlement_transfer_check(jsonb)"
TRANSFER_PREVIEW = "public.ledger_settlement_transfer_preview(uuid, jsonb)"
TRANSFER = "public.ledger_settlement_transfer_record(jsonb)"
TRANSFERS_LIST = "public.ledger_settlement_transfers_list()"
BLOCK = "ledger_settlement_transfers_arrangement_check"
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
TABLES_SQL = f"""
    CREATE TABLE {TRANSFERS} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        source_currency character(3) NOT NULL CHECK (source_currency ~ '^[A-Z]{{3}}$' AND source_currency <> 'INR'),
        sent_minor bigint NOT NULL CHECK (sent_minor BETWEEN 1 AND 9999999999999),  -- what was converted
        received_inr_paise bigint CHECK (received_inr_paise BETWEEN 1 AND 9999999999999),
        rate text CHECK (rate ~ '^(0|[1-9][0-9]{{0,5}})([.][0-9]{{1,10}})?$' AND rate ~ '[1-9]'),  -- INR per unit, as typed
        reference text CHECK (reference ~ '^[A-Za-z0-9_/.-]{{1,64}}$'),
        sent_on date CHECK (sent_on >= DATE '2020-01-01'),
        received_on date CHECK (received_on >= DATE '2020-01-01'),
        note text CHECK (char_length(note) BETWEEN 1 AND 500),
        supersedes_id bigint UNIQUE REFERENCES {TRANSFERS} (id),
        actor_user_id uuid NOT NULL,
        grant_id uuid NOT NULL UNIQUE,
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        CONSTRAINT {BLOCK} CHECK (false)  -- gate P-14: only a later migration replaces this
    );
    CREATE TABLE {PAYOUTS} (  -- a payout may be in many transfers, a transfer may cover many payouts
        transfer_id bigint NOT NULL REFERENCES {TRANSFERS} (id),
        settlement_id bigint NOT NULL REFERENCES public.ledger_settlements (id),
        covered_minor bigint NOT NULL CHECK (covered_minor BETWEEN 1 AND 9999999999999),
        PRIMARY KEY (transfer_id, settlement_id)
    );
    CREATE INDEX ledger_settlement_transfer_payouts_settlement_idx ON {PAYOUTS} (settlement_id);
    CREATE TABLE {RETENTIONS} (  -- unclassified: never a cost by default
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        transfer_id bigint NOT NULL REFERENCES {TRANSFERS} (id),
        currency character(3) NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$'),
        amount_minor bigint NOT NULL CHECK (amount_minor BETWEEN 1 AND 9999999999999)
    );
    CREATE TABLE {CLASSES} (  -- nothing writes it: no classification rule is approved
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        retention_id bigint NOT NULL REFERENCES {RETENTIONS} (id),
        classification text NOT NULL CHECK (char_length(classification) BETWEEN 1 AND 200),
        actor_user_id uuid NOT NULL,
        grant_id uuid NOT NULL UNIQUE,
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
    );
    CREATE TABLE {DOCUMENTS} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        receipt_id bigint REFERENCES {RECEIPTS} (id),
        transfer_id bigint REFERENCES {TRANSFERS} (id),
        class_id bigint REFERENCES {CLASSES} (id),
        kind text NOT NULL CHECK (kind IN ({_RECORDS._Q(KINDS)})),
        sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{{64}}$'),
        name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 255 AND name !~ '[[:cntrl:]/\\\\]'),
        recorded_at timestamptz NOT NULL DEFAULT now(),
        CHECK (num_nonnulls(receipt_id, transfer_id, class_id) = 1),
        UNIQUE (receipt_id, sha256), UNIQUE (transfer_id, sha256), UNIQUE (class_id, sha256),
        UNIQUE (transfer_id, id)
    );
    CREATE TABLE {DEDUCTIONS} (  -- each with the document of the same transfer that proves it
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        transfer_id bigint NOT NULL REFERENCES {TRANSFERS} (id),
        document_id bigint NOT NULL,
        reason text NOT NULL CHECK (char_length(reason) BETWEEN 1 AND 100),
        currency character(3) NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$'),
        amount_minor bigint NOT NULL CHECK (amount_minor BETWEEN 1 AND 9999999999999),
        FOREIGN KEY (transfer_id, document_id) REFERENCES {DOCUMENTS} (transfer_id, id)
    )
"""

def _isolation_guard(name: str) -> str:
    """The first statement: at a stricter level an old view would hide a sign-out, or rows committed before a lock."""
    return f"""        IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION '{name} needs READ COMMITTED' USING ERRCODE = 'invalid_transaction_state';
        END IF;
"""


# The one place that decides whose passkey counts. The caller has made every check that needs no grant, taken its locks
# and written nothing, and rolls back on any result but 'ok': the grant stays unspent. The passkey's own session must be
# live now (another one is no substitute), and both rows stay locked until the transaction ends.
OWNER_GRANT_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_owner_grant(p_action text, p_target text, p_params jsonb, p_anchor text,
                                                         OUT o_result text, OUT o_grant uuid, OUT o_actor uuid)
    LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_owner uuid := ({_BATCHES.POLICY_NOW}); v_session uuid;
    BEGIN
{_isolation_guard("ledger_settlement_owner_grant")}\
        IF v_owner IS NULL THEN
            o_result := 'owner_unset'; RETURN;
        ELSIF NOT EXISTS (SELECT 1 FROM public.users u WHERE u.id = v_owner AND u.is_active AND u.role = 'admin') THEN
            o_result := 'owner_inactive'; RETURN;
        END IF;
        o_grant := public.stepup_authorize(p_action, p_target, p_params, p_anchor);
        IF o_grant IS NULL THEN  -- required whatever stepup_enforcement says (0082's rule)
            o_result := 'step_up_required'; RETURN;
        END IF;
        SELECT g.user_id, g.session_id INTO o_actor, v_session FROM public.stepup_grants g WHERE g.id = o_grant;
        IF o_actor IS DISTINCT FROM v_owner THEN
            o_result := 'not_owner'; RETURN;
        END IF;
        PERFORM 1 FROM public.users u WHERE u.id = o_actor FOR SHARE;
        PERFORM 1 FROM public.sessions live WHERE live.id = v_session FOR SHARE;
        -- a new statement: it reads what was committed before the locks were granted
        o_result := CASE WHEN EXISTS (
            SELECT 1 FROM public.users u JOIN public.sessions live ON live.user_id = u.id
            WHERE u.id = o_actor AND live.id = v_session AND u.role = 'admin' AND u.is_active AND live.revoked_at IS NULL
              AND live.idle_expires_at > clock_timestamp() AND live.absolute_expires_at > clock_timestamp())
            THEN 'ok' ELSE 'not_authorized' END;
    END $$
"""


# SR-A3-6: a file does not say when it was exported, so it counts as older than anything the provider's API reported
FILE_IS_OLDER = """
          AND NOT EXISTS (SELECT 1 FROM public.ledger_settlement_line_states t
                          JOIN public.ledger_settlement_batches b ON b.id = t.batch_id
                          WHERE t.line_id = l.id AND b.source <> 'file')"""



def _preview_sql() -> str:
    """0122's body (its session check and its rule for a confirmed settlement stay) with one change: a line the API has
    reported is classed by its newest stored state, as the import will class it, not by what the file says."""
    file_says = """public.ledger_settlement_ready(p_provider, (x.e ->> 'settled')::boolean,
                                                                          (x.e ->> 'on_hold')::boolean,
                                                                          x.e ->> 'provider_status')"""
    cross = """                                       FROM jsonb_array_elements(p_rows) x (e)
                                       CROSS JOIN LATERAL"""
    sql = _SHARES.PREVIEW_SQL
    assert sql.count(file_says) == sql.count(cross) == 1 and sql.count("CREATE OR REPLACE FUNCTION ") == 1
    return sql.replace(file_says, """CASE WHEN api.id IS NULL
                                               THEN public.ledger_settlement_ready(p_provider,
                                                   (x.e ->> 'settled')::boolean, (x.e ->> 'on_hold')::boolean,
                                                   x.e ->> 'provider_status')
                                               ELSE public.ledger_settlement_ready(p_provider, api.settled, api.on_hold,
                                                                                   api.provider_status) END""").replace(
        cross, """                                       FROM jsonb_array_elements(p_rows) x (e)
                                       LEFT JOIN LATERAL (
                                           SELECT t.id, t.settled, t.on_hold, t.provider_status
                                           FROM public.ledger_settlements s
                                           JOIN public.ledger_settlement_lines l ON l.settlement_id = s.id
                                           JOIN public.ledger_settlement_line_states t ON t.line_id = l.id
                                           WHERE s.provider = p_provider
                                             AND s.provider_ref = x.e ->> 'settlement_ref'
                                             AND l.line_ref = x.e ->> 'line_ref'
                                             AND EXISTS (
                                                 SELECT 1 FROM public.ledger_settlement_line_states a
                                                 JOIN public.ledger_settlement_batches b ON b.id = a.batch_id
                                                 WHERE a.line_id = l.id AND b.source <> 'file')
                                           ORDER BY t.id DESC LIMIT 1) api ON true
                                       CROSS JOIN LATERAL""")


def _import_sql() -> str:
    """0094's body with two changes: the owner's grant in place of any administrator's, and a line state the API
    reported is never replaced from a file."""
    sql = _RECORDS.IMPORT_SQL
    state = "\n          AND NOT EXISTS (SELECT 1 FROM (SELECT t.settled, t.on_hold,"
    assert sql.count(state) == 1
    sql = sql.replace(state, FILE_IS_OLDER + state)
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
PREVIEW_SQL = _preview_sql()

# app.routers.ledger_settlements.documents_sha256 builds the same hash
DOCUMENTS_HASH = """encode(sha256(convert_to('documents-1' || E'\\n' || (
            SELECT string_agg(q.line, E'\\n' ORDER BY q.line COLLATE "C")
            FROM (SELECT concat_ws('|', d ->> 'kind', d ->> 'sha256', d ->> 'name') AS line
                  FROM jsonb_array_elements(v_docs) x (d)) q), 'UTF8')), 'hex')"""

# v_docs (an array) is not a list of distinct, whole documents
DOCUMENTS_BAD = f"""jsonb_array_length(v_docs) > {MAX_DOCUMENTS}
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(v_docs) x (d) WHERE CASE
                WHEN jsonb_typeof(d) <> 'object' THEN true
                ELSE (d - ARRAY['kind', 'sha256', 'name'] = '{{}}'::jsonb
                      AND jsonb_typeof(d -> 'sha256') = 'string' AND jsonb_typeof(d -> 'name') = 'string'
                      AND d ->> 'kind' IN ({_RECORDS._Q(KINDS)}) AND d ->> 'sha256' ~ '^[0-9a-f]{{64}}$'
                      AND char_length(d ->> 'name') BETWEEN 1 AND 255
                      AND d ->> 'name' !~ '[[:cntrl:]/\\\\]') IS NOT TRUE END)
           OR (SELECT count(DISTINCT d ->> 'sha256') FROM jsonb_array_elements(v_docs) x (d) WHERE
               jsonb_typeof(d) = 'object') <> jsonb_array_length(v_docs)"""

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
        IF (p_amount > 0 AND jsonb_array_length(v_docs) = 0) OR {DOCUMENTS_BAD} THEN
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
               AND NOT EXISTS (SELECT 1 FROM {RECEIPTS} x WHERE x.supersedes_id = c.id)
               UNION ALL
               SELECT 1 FROM {TRANSFERS} t WHERE upper(t.reference) = upper(p_reference) AND p_stage <> 'partner_received'
               AND NOT EXISTS (SELECT 1 FROM {TRANSFERS} x WHERE x.supersedes_id = t.id)) THEN
            RETURN jsonb_build_object('result', 'duplicate_reference');  -- one bank reference, one receipt or transfer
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

# ── the record of an international transfer: closed (gate P-14) ─────────────────────────────────────────────────────
TRANSFER_KEYS = ("deductions", "documents", "note", "payouts", "rate", "received_inr_paise", "received_on", "reference",
                 "retentions", "sent_minor", "sent_on", "source_currency", "supersedes")
MAX_PARTS = 10  # payouts, deductions or kept amounts of one record: the passkey's canonical text is at most 8192 long
_AMOUNT = "'^[1-9][0-9]{{0,12}}$'"
_NULL_OR = "(jsonb_typeof(p -> '{0}') = 'null' OR jsonb_typeof(p -> '{0}') = '{1}' AND {2})"


def _optional(key: str, kind: str, rule: str) -> str:
    return _NULL_OR.format(key, kind, rule.replace("@", f"(p ->> '{key}')"))


def _parts_bad(key: str, fields: str, rule: str) -> str:
    """Some element of the list is not an object with exactly these fields that follow the rule."""
    return (f"EXISTS (SELECT 1 FROM jsonb_array_elements(p -> '{key}') x (e) WHERE CASE WHEN jsonb_typeof(e) <> 'object' "
            f"THEN true ELSE (e - ARRAY[{fields}] = '{{}}'::jsonb AND {rule}) IS NOT TRUE END)")


_PART_AMOUNT = "jsonb_typeof(e -> '{0}') = 'number' AND e ->> '{0}' ~ '^[1-9][0-9]{{0,12}}$'"
_PART_CURRENCY = "jsonb_typeof(e -> 'currency') = 'string' AND e ->> 'currency' ~ '^[A-Z]{3}$'"
_LIVE = f"NOT EXISTS (SELECT 1 FROM {TRANSFERS} x WHERE x.supersedes_id = t.id)"

# Every check that needs no passkey, for the preview and the record alike; writes nothing. The caller of the record holds
# the settlement lock. The order is the design's: what is wrong first, then what has no approved rules, then the block.
TRANSFER_CHECK_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_transfer_check(p jsonb) RETURNS text LANGUAGE plpgsql STABLE {SEC} AS $$
    DECLARE v_owner uuid := ({_BATCHES.POLICY_NOW}); v_docs jsonb; v_cur text; v_sent numeric; v_old bigint; v_unit numeric;
            v_inr numeric; v_rate text; v_scale numeric; v_covered numeric; v_src numeric; v_day date;
    BEGIN
        IF jsonb_typeof(p) IS DISTINCT FROM 'object' THEN
            RETURN 'bad_request';
        ELSIF (SELECT array_agg(k ORDER BY k COLLATE "C") FROM jsonb_object_keys(p) k)
              IS DISTINCT FROM ARRAY[{_RECORDS._Q(TRANSFER_KEYS)}] THEN
            RETURN 'bad_request';  -- every value is named: an unknown one is null
        ELSIF (jsonb_typeof(p -> 'source_currency') = 'string' AND p ->> 'source_currency' ~ '^[A-Z]{{3}}$'
               AND jsonb_typeof(p -> 'sent_minor') = 'number' AND p ->> 'sent_minor' ~ {_AMOUNT.format()}
               AND {_optional("received_inr_paise", "number", "@ ~ " + _AMOUNT.format())}
               AND {_optional("rate", "string", "@ ~ '^(0|[1-9][0-9]{0,5})([.][0-9]{1,10})?$' AND @ ~ '[1-9]'")}
               AND {_optional("reference", "string", "@ ~ '^[A-Za-z0-9_/.-]{1,64}$'")}
               AND {_optional("sent_on", "string", "@ ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'")}
               AND {_optional("received_on", "string", "@ ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'")}
               AND {_optional("note", "string", "char_length(@) BETWEEN 1 AND 500 AND @ = btrim(@) AND @ !~ '[[:cntrl:]]'")}
               AND {_optional("supersedes", "number", "@ ~ '^[1-9][0-9]{0,15}$'")}
               AND jsonb_typeof(p -> 'payouts') = 'array' AND jsonb_typeof(p -> 'deductions') = 'array'
               AND jsonb_typeof(p -> 'retentions') = 'array' AND jsonb_typeof(p -> 'documents') = 'array') IS NOT TRUE THEN
            RETURN 'bad_request';
        END IF;
        BEGIN
            FOREACH v_day IN ARRAY ARRAY[(p ->> 'sent_on')::date, (p ->> 'received_on')::date] LOOP
                IF v_day < DATE '2020-01-01' OR v_day > current_date + 1 THEN
                    RETURN 'bad_request';
                END IF;
            END LOOP;
        EXCEPTION WHEN datetime_field_overflow OR invalid_datetime_format THEN
            RETURN 'bad_request';
        END;
        v_docs := p -> 'documents';
        IF jsonb_array_length(v_docs) = 0 OR {DOCUMENTS_BAD} THEN
            RETURN 'bad_request';
        ELSIF jsonb_array_length(p -> 'payouts') NOT BETWEEN 1 AND {MAX_PARTS}
              OR jsonb_array_length(p -> 'deductions') > {MAX_PARTS} OR jsonb_array_length(p -> 'retentions') > {MAX_PARTS}
              OR {_parts_bad("payouts", "'payout_ref', 'covered_minor'",
                             "jsonb_typeof(e -> 'payout_ref') = 'string' AND e ->> 'payout_ref' ~ '^[A-Za-z0-9_]{1,80}$' AND "
                             + _PART_AMOUNT.format("covered_minor"))}
              OR {_parts_bad("retentions", "'currency', 'amount_minor'",
                             _PART_CURRENCY + " AND " + _PART_AMOUNT.format("amount_minor"))}
              OR {_parts_bad("deductions", "'reason', 'currency', 'amount_minor', 'document_sha256'",
                             _PART_CURRENCY + " AND " + _PART_AMOUNT.format("amount_minor")
                             + " AND jsonb_typeof(e -> 'reason') = 'string' AND char_length(e ->> 'reason') BETWEEN 1 AND 100"
                             " AND e ->> 'reason' = btrim(e ->> 'reason') AND e ->> 'reason' !~ '[[:cntrl:]]'"
                             " AND jsonb_typeof(e -> 'document_sha256') = 'string'")} THEN
            RETURN 'bad_request';
        ELSIF EXISTS (SELECT 1 FROM jsonb_array_elements(p -> 'payouts') x (e) GROUP BY e ->> 'payout_ref'
                      HAVING count(*) > 1)
              OR EXISTS (SELECT 1 FROM jsonb_array_elements(p -> 'deductions') x (e) WHERE NOT EXISTS (
                         SELECT 1 FROM jsonb_array_elements(v_docs) y (d) WHERE d ->> 'sha256' = e ->> 'document_sha256')) THEN
            RETURN 'bad_request';  -- a deduction without its own document is not evidence
        END IF;
        IF v_owner IS NULL THEN
            RETURN 'owner_unset';
        ELSIF NOT EXISTS (SELECT 1 FROM public.users u WHERE u.id = v_owner AND u.is_active AND u.role = 'admin') THEN
            RETURN 'owner_inactive';
        END IF;
        v_cur := p ->> 'source_currency'; v_sent := (p ->> 'sent_minor')::numeric; v_old := (p ->> 'supersedes')::bigint;
        v_inr := (p ->> 'received_inr_paise')::numeric; v_rate := p ->> 'rate';
        SELECT ('1' || repeat('0', c.minor_digits))::numeric INTO v_unit
        FROM public.agency_currency_precision c WHERE c.currency = v_cur;
        IF v_cur = 'INR' OR v_unit IS NULL  -- a currency whose minor unit is not known is never guessed
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(p -> 'retentions') x (e) WHERE e ->> 'currency' <> v_cur)
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(p -> 'deductions') x (e)
                      WHERE e ->> 'currency' NOT IN (v_cur, 'INR'))
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(p -> 'payouts') x (e)
                      JOIN public.ledger_settlements s ON s.provider = 'stripe' AND s.provider_ref = e ->> 'payout_ref'
                      JOIN public.ledger_settlement_lines l ON l.settlement_id = s.id WHERE l.currency::text <> v_cur) THEN
            RETURN 'bad_currency';
        END IF;
        IF EXISTS (
               SELECT 1 FROM jsonb_array_elements(p -> 'payouts') x (e)
               LEFT JOIN public.ledger_settlements s ON s.provider = 'stripe' AND s.provider_ref = e ->> 'payout_ref'
               WHERE s.id IS NULL
                  OR (SELECT t.status FROM public.ledger_settlement_states t WHERE t.settlement_id = s.id
                      AND t.status IS NOT NULL ORDER BY t.id DESC LIMIT 1) IS DISTINCT FROM 'paid'
                  OR NOT EXISTS (SELECT 1 FROM public.ledger_settlement_lines l WHERE l.settlement_id = s.id)
                  OR EXISTS (SELECT 1 FROM public.ledger_settlement_lines l
                             LEFT JOIN LATERAL (SELECT t.settled, t.on_hold, t.provider_status
                                                FROM public.ledger_settlement_line_states t WHERE t.line_id = l.id
                                                ORDER BY t.id DESC LIMIT 1) st ON true
                             WHERE l.settlement_id = s.id AND NOT public.ledger_settlement_ready(
                                 'stripe', st.settled, st.on_hold, st.provider_status))) THEN
            RETURN 'payout_not_final';
        END IF;
        IF v_old IS NOT NULL AND NOT EXISTS (SELECT 1 FROM {TRANSFERS} t WHERE t.id = v_old) THEN
            RETURN 'not_found';
        ELSIF EXISTS (SELECT 1 FROM {TRANSFERS} t WHERE t.supersedes_id = v_old) THEN
            RETURN 'already_superseded';
        ELSIF EXISTS (
               SELECT 1 FROM jsonb_array_elements(p -> 'payouts') x (e)
               JOIN public.ledger_settlements s ON s.provider = 'stripe' AND s.provider_ref = e ->> 'payout_ref'
               WHERE (e ->> 'covered_minor')::numeric
                     + COALESCE((SELECT sum(c.covered_minor) FROM {PAYOUTS} c JOIN {TRANSFERS} t ON t.id = c.transfer_id
                                 WHERE c.settlement_id = s.id AND t.id IS DISTINCT FROM v_old AND {_LIVE}), 0)
                     > (SELECT sum(l.net_minor) FROM public.ledger_settlement_lines l WHERE l.settlement_id = s.id)) THEN
            RETURN 'over_allocated';
        END IF;
        -- two sums, each in its own currency; nothing is converted and a gap is never filled in
        SELECT sum((e ->> 'covered_minor')::numeric) INTO v_covered FROM jsonb_array_elements(p -> 'payouts') x (e);
        SELECT COALESCE(sum((e ->> 'amount_minor')::numeric), 0) INTO v_src
        FROM jsonb_array_elements((p -> 'deductions') || (p -> 'retentions')) x (e) WHERE e ->> 'currency' = v_cur;
        IF v_covered <> v_sent + v_src THEN
            RETURN 'unexplained_difference';
        END IF;
        IF v_inr IS NOT NULL AND v_rate IS NOT NULL THEN
            -- |Q - P| <= half the last typed decimal of the rate on the amount sent, plus half a paisa for the bank's own
            -- rounding; both sides times 2 x v_unit x v_scale, so whole numbers only
            v_scale := ('1' || repeat('0', char_length(split_part(v_rate, '.', 2))))::numeric;
            SELECT v_inr + COALESCE(sum((e ->> 'amount_minor')::numeric), 0) INTO v_inr
            FROM jsonb_array_elements(p -> 'deductions') x (e) WHERE e ->> 'currency' = 'INR';
            IF 2 * abs(v_inr * v_unit * v_scale - v_sent * 100 * replace(v_rate, '.', '')::numeric)
               > v_sent * 100 + v_unit * v_scale THEN
                RETURN 'unexplained_difference';
            END IF;
        END IF;
        IF p ->> 'reference' IS NOT NULL AND (
               EXISTS (SELECT 1 FROM {TRANSFERS} t WHERE upper(t.reference) = upper(p ->> 'reference')
                       AND t.id IS DISTINCT FROM v_old AND {_LIVE})
               OR EXISTS (SELECT 1 FROM {RECEIPTS} c WHERE upper(c.reference) = upper(p ->> 'reference')
                          AND c.stage <> 'partner_received' AND c.amount_minor > 0
                          AND NOT EXISTS (SELECT 1 FROM {RECEIPTS} x WHERE x.supersedes_id = c.id))) THEN
            RETURN 'duplicate_reference';
        ELSIF EXISTS (SELECT 1 FROM {PAYOUTS} c JOIN public.ledger_settlement_lines l ON l.settlement_id = c.settlement_id
                      JOIN public.ledger_settlement_matches m ON m.line_id = l.id
                      JOIN public.ledger_fx_settlements f ON f.donation_id = m.donation_id WHERE c.transfer_id = v_old) THEN
            RETURN 'already_used_for_settlement';  -- Q-116: no reversal mechanism exists
        ELSIF EXISTS (SELECT 1 FROM jsonb_array_elements(p -> 'payouts') x (e)
                      JOIN public.ledger_settlements s ON s.provider = 'stripe' AND s.provider_ref = e ->> 'payout_ref'
                      WHERE (e ->> 'covered_minor')::numeric <> (SELECT sum(l.net_minor)
                            FROM public.ledger_settlement_lines l WHERE l.settlement_id = s.id)) THEN
            RETURN 'partial_transfer_rules_not_approved';
        ELSIF jsonb_array_length(p -> 'payouts') > 1 THEN
            RETURN 'combined_transfer_rules_not_approved';
        ELSIF jsonb_array_length(p -> 'deductions') > 0 THEN
            RETURN 'deduction_rules_not_approved';
        ELSIF jsonb_array_length(p -> 'retentions') > 0 THEN
            RETURN 'retention_rules_not_approved';
        ELSIF EXISTS (SELECT 1 FROM pg_catalog.pg_constraint WHERE conrelid = '{TRANSFERS}'::regclass
                      AND conname = '{BLOCK}') THEN
            RETURN 'arrangement_not_approved';  -- the CHECK refuses the row anyway: answered before the passkey is used
        END IF;
        RETURN 'ok';
    END $$
"""

TRANSFER_PREVIEW_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_transfer_preview(p_actor uuid, p_transfer jsonb) RETURNS jsonb
    LANGUAGE plpgsql STABLE {_RECORDS.DEFINER} AS $$
    DECLARE v_result text;
    BEGIN
{_isolation_guard("ledger_settlement_transfer_preview")}\
        -- signed in, as in 0122, 0135 and 0137; it does not show that this administrator asked
        IF NOT EXISTS (SELECT 1 FROM public.users u JOIN public.sessions live ON live.user_id = u.id
                       WHERE u.id = p_actor AND u.role = 'admin' AND u.is_active AND live.revoked_at IS NULL
                         AND live.idle_expires_at > clock_timestamp()
                         AND live.absolute_expires_at > clock_timestamp()) THEN
            RETURN jsonb_build_object('result', 'not_authorized');
        END IF;
        v_result := public.ledger_settlement_transfer_check(p_transfer);
        RETURN jsonb_build_object('result', CASE v_result WHEN 'ok' THEN 'preview' ELSE v_result END);
    END $$
"""

# The passkey names the whole record: app.routers.ledger_settlements builds the same parameters and target.
TRANSFER_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_transfer_record(p_transfer jsonb) RETURNS jsonb
    LANGUAGE plpgsql {_RECORDS.DEFINER} AS $$
    DECLARE v_docs jsonb := p_transfer -> 'documents'; v_params jsonb; v_result text; v_grant uuid; v_actor uuid; v_id bigint;
    BEGIN
        PERFORM {_RECORDS.LOCK};
        PERFORM 1 FROM {TRANSFERS} t WHERE t.id::text = p_transfer ->> 'supersedes' FOR UPDATE;
        v_result := public.ledger_settlement_transfer_check(p_transfer);
        IF v_result <> 'ok' THEN
            RETURN jsonb_build_object('result', v_result);
        END IF;
        v_params := (p_transfer - 'documents') || jsonb_build_object('documents_sha256', {DOCUMENTS_HASH});
        SELECT a.o_result, a.o_grant, a.o_actor INTO v_result, v_grant, v_actor
        FROM public.ledger_settlement_owner_grant('{TRANSFER_ACTION}',
            'settlement-transfer:' || public.stepup_params_hash(v_params), v_params,
            'ledger_settlement_transfers.insert') a;
        IF v_result <> 'ok' THEN
            RETURN jsonb_build_object('result', v_result);  -- the caller rolls back: the grant stays unspent
        END IF;
        INSERT INTO {TRANSFERS} (source_currency, sent_minor, received_inr_paise, rate, reference, sent_on, received_on,
                                 note, supersedes_id, actor_user_id, grant_id)
        VALUES (p_transfer ->> 'source_currency', (p_transfer ->> 'sent_minor')::bigint,
                (p_transfer ->> 'received_inr_paise')::bigint, p_transfer ->> 'rate', p_transfer ->> 'reference',
                (p_transfer ->> 'sent_on')::date, (p_transfer ->> 'received_on')::date, p_transfer ->> 'note',
                (p_transfer ->> 'supersedes')::bigint, v_actor, v_grant)
        RETURNING id INTO v_id;
        INSERT INTO {DOCUMENTS} (transfer_id, kind, sha256, name)
        SELECT v_id, d ->> 'kind', d ->> 'sha256', d ->> 'name'
        FROM jsonb_array_elements(v_docs) WITH ORDINALITY x (d, n) ORDER BY n;
        INSERT INTO {PAYOUTS} (transfer_id, settlement_id, covered_minor)
        SELECT v_id, s.id, (e ->> 'covered_minor')::bigint FROM jsonb_array_elements(p_transfer -> 'payouts') x (e)
        JOIN public.ledger_settlements s ON s.provider = 'stripe' AND s.provider_ref = e ->> 'payout_ref';
        INSERT INTO {DEDUCTIONS} (transfer_id, document_id, reason, currency, amount_minor)
        SELECT v_id, d.id, e ->> 'reason', e ->> 'currency', (e ->> 'amount_minor')::bigint
        FROM jsonb_array_elements(p_transfer -> 'deductions') WITH ORDINALITY x (e, n)
        JOIN {DOCUMENTS} d ON d.transfer_id = v_id AND d.sha256 = e ->> 'document_sha256' ORDER BY n;
        INSERT INTO {RETENTIONS} (transfer_id, currency, amount_minor)
        SELECT v_id, e ->> 'currency', (e ->> 'amount_minor')::bigint
        FROM jsonb_array_elements(p_transfer -> 'retentions') WITH ORDINALITY x (e, n) ORDER BY n;
        RETURN jsonb_build_object('result', 'recorded', 'transfer_id', v_id);
    END $$
"""

TRANSFERS_LIST_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_transfers_list()
    RETURNS TABLE (o_id bigint, o_source_currency text, o_sent_minor bigint, o_received_inr_paise bigint, o_rate text,
                   o_reference text, o_sent_on date, o_received_on date, o_note text, o_supersedes_id bigint,
                   o_current boolean, o_recorded_at timestamptz, o_payouts jsonb, o_deductions jsonb, o_retentions jsonb,
                   o_documents jsonb)
    LANGUAGE sql STABLE {_RECORDS.DEFINER} AS $$
        SELECT t.id, t.source_currency::text, t.sent_minor, t.received_inr_paise, t.rate, t.reference, t.sent_on,
               t.received_on, t.note, t.supersedes_id, {_LIVE}, t.recorded_at,
               COALESCE((SELECT jsonb_agg(jsonb_build_object('payout_ref', s.provider_ref, 'covered_minor', c.covered_minor)
                                          ORDER BY s.provider_ref) FROM {PAYOUTS} c
                         JOIN public.ledger_settlements s ON s.id = c.settlement_id WHERE c.transfer_id = t.id), '[]'::jsonb),
               COALESCE((SELECT jsonb_agg(jsonb_build_object('reason', c.reason, 'currency', c.currency::text,
                                                             'amount_minor', c.amount_minor, 'document_sha256', d.sha256)
                                          ORDER BY c.id) FROM {DEDUCTIONS} c
                         JOIN {DOCUMENTS} d ON d.id = c.document_id WHERE c.transfer_id = t.id), '[]'::jsonb),
               COALESCE((SELECT jsonb_agg(jsonb_build_object(
                             'currency', c.currency::text, 'amount_minor', c.amount_minor, 'classification',
                             (SELECT k.classification FROM {CLASSES} k WHERE k.retention_id = c.id ORDER BY k.id DESC LIMIT 1))
                                          ORDER BY c.id) FROM {RETENTIONS} c WHERE c.transfer_id = t.id), '[]'::jsonb),
               COALESCE((SELECT jsonb_agg(jsonb_build_object('kind', d.kind, 'sha256', d.sha256, 'name', d.name)
                                          ORDER BY d.id) FROM {DOCUMENTS} d WHERE d.transfer_id = t.id), '[]'::jsonb)
        FROM {TRANSFERS} t ORDER BY t.id DESC LIMIT 1000
    $$
"""

GUARD_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_owner_guard() RETURNS trigger LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_row jsonb := to_jsonb(NEW); v_action text; v_grant uuid; v_actor uuid;
    BEGIN
        -- decided here, not by a WHEN or trigger arguments: the verifier pins this body and refuses both on a trigger
        IF TG_TABLE_NAME = 'ledger_settlement_batches' THEN
            IF v_row ->> 'source' <> 'file' THEN
                RETURN NEW;
            END IF;
            v_action := '{_RECORDS.ACTION}';
            v_grant := (v_row ->> 'grant_id')::uuid;
            v_actor := (v_row ->> 'imported_by')::uuid;
        ELSIF v_row ? 'grant_id' THEN  -- a receipt or a transfer; for a classification there is no action: refused
            v_action := CASE TG_TABLE_NAME WHEN 'ledger_settlement_receipts' THEN '{ACTION}'
                                           WHEN 'ledger_settlement_transfers' THEN '{TRANSFER_ACTION}' END;
            v_grant := (v_row ->> 'grant_id')::uuid;
            v_actor := (v_row ->> 'actor_user_id')::uuid;
        ELSIF v_row ->> 'receipt_id' IS NOT NULL THEN  -- a document of a receipt
            v_action := '{ACTION}';
            SELECT r.grant_id, r.actor_user_id INTO v_grant, v_actor FROM {RECEIPTS} r
            WHERE r.id = (v_row ->> 'receipt_id')::bigint;
        ELSIF v_row ->> 'transfer_id' IS NOT NULL THEN  -- a part or a document of a transfer
            v_action := '{TRANSFER_ACTION}';
            SELECT t.grant_id, t.actor_user_id INTO v_grant, v_actor FROM {TRANSFERS} t
            WHERE t.id = (v_row ->> 'transfer_id')::bigint;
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
NEW_TABLES = tuple(t.removeprefix("public.") for t in (TRANSFERS, PAYOUTS, RETENTIONS, CLASSES, DOCUMENTS, DEDUCTIONS))
GUARDED = ("ledger_settlement_batches", "ledger_settlement_receipts", *NEW_TABLES)

_TABLES = ("ledger_settlement_receipts", *NEW_TABLES)
_CLOSED = (OWNER_GRANT, GUARD, TRANSFER_CHECK)
_OPEN = (_RECORDS.IMPORT, RECEIPT, _RECORDS.RECEIPTS_LIST, TRANSFER_PREVIEW, TRANSFER, TRANSFERS_LIST)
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
        IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_constraint WHERE conrelid = '{TRANSFERS}'::regclass
                       AND conname = '{BLOCK}' AND convalidated AND pg_catalog.pg_get_constraintdef(oid) = 'CHECK (false)') THEN
            RAISE EXCEPTION '{revision} stopped: the transfer record is not closed';
        END IF;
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
    op.execute(TABLES_SQL)
    for table in NEW_TABLES:
        op.execute(f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON public.{table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {table}_append_only_truncate BEFORE TRUNCATE ON public.{table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"REVOKE ALL ON public.{table} FROM {EVERYONE}")  # 0007's default privileges
        if f"public.{table}" != PAYOUTS:  # it has no sequence
            op.execute(f"REVOKE ALL ON SEQUENCE public.{table}_id_seq FROM {EVERYONE}")
        op.execute(f"GRANT SELECT ON public.{table} TO hyperchat_readonly")
    op.execute(f"DROP FUNCTION {_RECORDS.RECEIPT}, {_RECORDS.RECEIPTS_LIST}")
    for sql in (OWNER_GRANT_SQL, IMPORT_SQL, PREVIEW_SQL, RECEIPT_SQL, RECEIPTS_LIST_SQL, TRANSFER_CHECK_SQL, TRANSFER_PREVIEW_SQL,
                TRANSFER_SQL, TRANSFERS_LIST_SQL, GUARD_SQL):
        op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {OWNER_GRANT}, {GUARD}, {TRANSFER_CHECK}, {RECEIPT}, {_RECORDS.RECEIPTS_LIST}, "
               f"{TRANSFER_PREVIEW}, {TRANSFER}, {TRANSFERS_LIST} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RECEIPT}, {_RECORDS.RECEIPTS_LIST}, {TRANSFER_PREVIEW}, {TRANSFER}, "
               f"{TRANSFERS_LIST} TO hyperchat_app")
    for table in GUARDED:
        op.execute(f"CREATE TRIGGER {table}_owner_guard BEFORE INSERT ON public.{table} FOR EACH ROW "
                   f"EXECUTE FUNCTION {GUARD}")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {RECEIPTS} WHERE source = 'owner_passkey') OR EXISTS (SELECT 1 FROM {DOCUMENTS})
               OR EXISTS (SELECT 1 FROM {TRANSFERS}) THEN
                RAISE EXCEPTION 'downgrade of {revision} refused: receipts or transfers of the recorded owner exist '
                                '(rollback of a deployed ledger is a restore)';
            END IF;
        END $$
    """)
    for table in GUARDED:
        op.execute(f"DROP TRIGGER {table}_owner_guard ON public.{table}")
    op.execute(f"DROP FUNCTION {GUARD}, {RECEIPT}, {_RECORDS.RECEIPTS_LIST}, {TRANSFER_PREVIEW}, {TRANSFER}, "
               f"{TRANSFERS_LIST}, {TRANSFER_CHECK}")
    op.execute("DROP TABLE " + ", ".join(f"public.{table}" for table in NEW_TABLES))
    op.execute(f"ALTER TABLE {RECEIPTS} DROP CONSTRAINT ledger_settlement_receipts_owner_check, "
               "DROP CONSTRAINT ledger_settlement_receipts_actor_check, "
               "DROP CONSTRAINT ledger_settlement_receipts_source_check, "
               "DROP COLUMN actor_user_id, DROP COLUMN grant_id, "
               "ADD CONSTRAINT ledger_settlement_receipts_source_check "
               "CHECK (source IN ('owner_entry', 'statement_import'))")
    op.execute(_RECORDS.IMPORT_SQL.replace("CREATE FUNCTION ", "CREATE OR REPLACE FUNCTION "))  # keeps its grants
    op.execute(_SHARES.PREVIEW_SQL)
    op.execute(f"DROP FUNCTION {OWNER_GRANT}")
    op.execute(_RECORDS.RECEIPT_SQL)
    op.execute(_RECORDS.RECEIPTS_LIST_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {_RECORDS.RECEIPT}, {_RECORDS.RECEIPTS_LIST} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_RECORDS.RECEIPTS_LIST} TO hyperchat_app")
    _action_check(OLD_ACTIONS, valid=False)  # challenges already issued for the action stay as history (0113)
