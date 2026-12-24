"""The history of the settlement-evidence hold.

Revision ID: 0145
Revises: 0123

0122 holds a creator's account while the settlement evidence of one converted donation (a foreign currency, or through
Stripe) contradicts itself, or while the booked shares are not the approved split. 0145 records every start, change and end
of that hold, in the transaction that caused it.

* ledger_fx_hold_events: append-only (0067's guard, for the owner too). One row per event of a donation's hold: `placed`,
  `changed` (another reason, or other evidence) or `cleared`, with the reasons, the evidence that was judged (ids, amounts and
  a SHA-256), since when it is held, the login, the tables whose rows caused it and the settlement batch they came with; the
  batch names the person and the approval of an import. Rows are numbered without gaps, and each carries the SHA-256 of the
  row before it. A result equal to the newest row writes nothing, so evidence that is read again adds no row.
* When: the eleven tables the hold is calculated from note, per statement, which donations or settlements they touched
  (ledger_fx_hold_pending, empty again at every commit). One deferred trigger judges each noted donation once, just before
  the commit. It takes one database-wide lock, the last of the transaction, and reads afterwards, so two transactions that
  each bring half of a contradiction are judged one after the other. It needs READ COMMITTED.
* A failure to record undoes the whole transaction, the evidence included (SQLSTATE HH145). The caller then calls
  ledger_fx_hold_alert() in a new transaction: a fixed critical alert, at most one an hour, no arguments. hyperchat_app (the
  settlement import) and hyperchat_ledger_poster may execute it; the settlement sync has its own alert (0099).
* What a payout reads: payout_blocks_in_force shows the calculated hold as before, and the hold that is open in the history
  of a donation the calculation does not name (ledger_fx_recorded_holds). Either one is enough. Nothing else is held or released.
* The end: `cleared` needs the approved split and, when settlement evidence was ever part of this hold, evidence that agrees
  (0122: a usable settlement with a verified bank receipt). Until then the reason is `awaiting_verified_evidence`. There is no
  function, switch or time limit that ends a hold.
* Installation judges every converted donation once (origin `installation`: the true start is not known). The owner runs
  ledger_fx_hold_reassess('restore') after a restore, before payouts, and a later migration that changes how evidence is
  judged runs it with 'installation'.
* app.ledger.check, L10: a donation whose newest row is not what is calculated now, and a row that does not follow from the
  one before it (ledger_fx_hold_gaps, for hyperchat_readonly).

No runtime role writes either table or executes any other function; hyperchat_readonly reads the history. Rupee donations
through Razorpay are never judged and get no row. A later table the hold is calculated from needs the same trigger.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0145"
down_revision = "0123"
branch_labels = None
depends_on = None

_HERE = pathlib.Path(__file__).parent


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_HELD = _load(_HERE / "0123_ledger_held_funds.py")
_FX = _HELD._FX
_once = _FX._once
_PAYOUT_LOCK = _load(_HERE / "0090_ledger_payout_batches.py").LOCK_SPACE  # 0097's fence

EVERYONE, READER, CONVERTED = _FX.EVERYONE, _HELD.READER, _FX.CONVERTED
EVENTS = "public.ledger_fx_hold_events"
PENDING = "public.ledger_fx_hold_pending"
REASONS = "public.ledger_fx_hold_reasons(uuid)"
DUE = "public.ledger_fx_hold_due(uuid)"
JUDGE = "public.ledger_fx_hold_judge(uuid, text, text[], bigint)"
NOTE = "public.ledger_fx_hold_note()"
RECORD = "public.ledger_fx_hold_record()"
RECORDED = "public.ledger_fx_recorded_holds(uuid)"
REASSESS = "public.ledger_fx_hold_reassess(text)"
GAPS = "public.ledger_fx_hold_gaps()"
ALERT = "public.ledger_fx_hold_alert()"
ALERTERS = ("hyperchat_app", _FX.POSTER)
ALERT_KIND = "fx_hold_history_failed"
OWNER_ONLY = (REASONS, DUE, JUDGE, NOTE, RECORD, RECORDED, REASSESS)
# every table ledger_fx_account_holds reads, directly or through 0122's rules
SOURCES = ("public.ledger_entries", *_FX.FENCED)
EVIDENCE = "('conflict', 'duplicate', 'withdrawn', 'unresolved')"
LOCK = "pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat.fx-hold-history', 0))"
FAILED = "HH145"  # SQLSTATE of a transaction undone because its history could not be recorded
_DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, pg_temp"

TABLE_SQL = (f"""
    CREATE TABLE {EVENTS} (
        id bigint PRIMARY KEY CHECK (id > 0),  -- no gaps: counted under the history's lock
        donation_id uuid NOT NULL,  -- no FK, as ledger_entries
        seq integer NOT NULL CHECK (seq > 0),
        streamer_id uuid NOT NULL,
        event text NOT NULL CHECK (event IN ('placed', 'changed', 'cleared')),
        reasons text[] NOT NULL CHECK (reasons <@ ARRAY['conflict', 'duplicate', 'withdrawn', 'unresolved', 'wrong_split',
                                                        'awaiting_verified_evidence']),
        needs_evidence boolean NOT NULL,  -- settlement evidence was part of this hold: only evidence that agrees ends it
        since timestamptz NOT NULL,       -- when this hold was first recorded
        evidence jsonb NOT NULL,
        evidence_sha256 text NOT NULL CHECK (evidence_sha256 ~ '^[0-9a-f]{{64}}$'),
        origin text NOT NULL CHECK (origin IN ('change', 'installation', 'restore')),
        sources text[] NOT NULL,          -- the tables whose rows caused it
        batch_id bigint,                  -- ledger_settlement_batches: names the person and the approval of an import
        recorded_by text NOT NULL,        -- the database login
        recorded_at timestamptz NOT NULL,
        txid bigint NOT NULL,
        prev_hash text,
        row_hash text NOT NULL,
        UNIQUE (donation_id, seq),
        CHECK ((event = 'cleared') = (cardinality(reasons) = 0)),
        CHECK ((id = 1) = (prev_hash IS NULL)),
        CHECK (seq > 1 OR event = 'placed')
    )
""", f"CREATE INDEX ledger_fx_hold_events_streamer ON {EVENTS} (streamer_id, donation_id, seq DESC)", f"""
    CREATE TABLE {PENDING} (  -- this transaction's notes: a donation, or a settlement whose donations are looked up at the end
        source text NOT NULL,
        donation_id uuid,
        provider text,
        settlement_ref text,
        batch_id bigint,
        CHECK ((donation_id IS NULL) = (provider IS NOT NULL AND settlement_ref IS NOT NULL))
    )
""", "CREATE INDEX ledger_settlement_matches_donation_idx ON public.ledger_settlement_matches (donation_id)")


# ── what holds one donation: 0123's own text, for a donation in place of a creator, with both answers apart ──
def _reasons_sql() -> str:
    sql = _once(_HELD.HOLDS_SQL, "CREATE OR REPLACE FUNCTION public.ledger_fx_account_holds(p_streamer uuid)\n"
                                 "    RETURNS TABLE (o_donation_id uuid, o_since timestamptz, o_detail text)\n",
                "CREATE FUNCTION public.ledger_fx_hold_reasons(p_donation uuid)\n"
                "    RETURNS TABLE (o_streamer_id uuid, o_evidence text, o_wrong_split boolean)\n")
    sql = _once(sql, "WHERE l.streamer_id = p_streamer AND", "WHERE l.donation_id = p_donation AND")
    sql = _once(sql, "SELECT l.donation_id, max(l.posted_at) AS since,",
                "SELECT l.donation_id, (array_agg(l.streamer_id ORDER BY l.id))[1] AS streamer_id,")
    head, rest = sql.split("        SELECT x.donation_id, x.since,\n")
    tail = rest.split("        FROM x CROSS JOIN LATERAL", 1)[1]
    source, condition = tail.split(f"        WHERE o.evidence IN {EVIDENCE}\n           OR ")
    split, end = condition.split(" IS NOT TRUE", 1)
    end = end[end.index("\n"):]
    return (f"{head}        SELECT x.streamer_id, o.evidence,\n               {split} IS NOT TRUE\n"
            f"        FROM x CROSS JOIN LATERAL{source.rstrip()}{end}")


REASONS_SQL = _reasons_sql()

# what the history lacks for this donation now: no row when it already says so
# shortcut: each line's settlement is added up again (0122), so one settlement costs lines x foreign donations at commit;
# keep the sums of a settlement in a row of their own when settlements grow beyond some thousand foreign donations
DUE_SQL = f"""
    CREATE FUNCTION public.ledger_fx_hold_due(p_donation uuid)
    RETURNS TABLE (o_event text, o_streamer_id uuid, o_seq integer, o_reasons text[], o_needs_evidence boolean,
                   o_since timestamptz, o_evidence jsonb, o_sha256 text)
    LANGUAGE plpgsql STABLE {_DEFINER} AS $$
    DECLARE
        r record;
        e {EVENTS}%ROWTYPE;
        v_open boolean;
    BEGIN
        SELECT * INTO e FROM {EVENTS} x WHERE x.donation_id = p_donation ORDER BY x.seq DESC LIMIT 1;
        v_open := COALESCE(e.event <> 'cleared', false);
        SELECT * INTO r FROM public.ledger_fx_hold_reasons(p_donation);
        IF NOT FOUND THEN
            RETURN;  -- not a converted donation of the ledger; an open hold stays open
        END IF;
        o_reasons := array_remove(ARRAY[CASE WHEN r.o_evidence IN {EVIDENCE} THEN r.o_evidence END,
                                        CASE WHEN r.o_wrong_split THEN 'wrong_split' END], NULL);
        o_needs_evidence := (v_open AND e.needs_evidence) OR r.o_evidence IN {EVIDENCE};
        IF cardinality(o_reasons) = 0 AND o_needs_evidence AND r.o_evidence <> 'agrees' THEN
            o_reasons := ARRAY['awaiting_verified_evidence'];  -- the contradiction is gone, and nothing verified replaced it
        END IF;
        IF cardinality(o_reasons) = 0 AND NOT v_open THEN
            RETURN;
        END IF;
        WITH l AS (  -- the lines that were ever this donation's, each with its newest match
            SELECT sl.id, sl.settlement_id, sl.kind, sl.currency, sl.gross_minor, sl.net_minor, m.class, m.donation_id
            FROM public.ledger_settlement_lines sl
            JOIN LATERAL (SELECT t.class, t.donation_id FROM public.ledger_settlement_matches t
                          WHERE t.line_id = sl.id ORDER BY t.id DESC LIMIT 1) m ON true
            WHERE sl.id IN (SELECT o.line_id FROM public.ledger_settlement_matches o WHERE o.donation_id = p_donation)),
        s AS (SELECT z.id, z.provider, z.provider_ref FROM public.ledger_settlements z
              WHERE z.id IN (SELECT l.settlement_id FROM l))
        SELECT jsonb_build_object(
            'state', r.o_evidence,
            'lines', (SELECT COALESCE(jsonb_agg(jsonb_build_object(
                          'line', l.id, 'settlement', l.settlement_id, 'kind', l.kind, 'currency', l.currency,
                          'gross_minor', l.gross_minor, 'net_minor', l.net_minor, 'class', l.class,
                          'this_donation', l.donation_id IS NOT DISTINCT FROM p_donation,
                          'usable', public.ledger_fx_line_usable(l.id)) ORDER BY l.id), '[]'::jsonb) FROM l),
            'settlements', (SELECT COALESCE(jsonb_agg(jsonb_build_object(
                          'settlement', s.id, 'confirmed', public.ledger_settlement_confirmed(s.id),
                          'status', (SELECT t.status FROM public.ledger_settlement_states t WHERE t.settlement_id = s.id
                                     AND t.status IS NOT NULL ORDER BY t.id DESC LIMIT 1)) ORDER BY s.id),
                          '[]'::jsonb) FROM s),
            'receipts', (WITH RECURSIVE chain (id) AS (  -- every receipt 0122 asks: by reference or UTR, and its corrections
                             SELECT c.id FROM public.ledger_settlement_receipts c JOIN s ON s.provider = c.provider
                                  AND (c.settlement_ref = s.provider_ref OR c.reference IN (
                                      SELECT u.utr FROM public.ledger_settlement_states u WHERE u.settlement_id = s.id))
                             UNION
                             SELECT x.id FROM public.ledger_settlement_receipts x JOIN chain ON x.supersedes_id = chain.id)
                         SELECT COALESCE(jsonb_agg(jsonb_build_object(
                          'receipt', c.id, 'settlement', z.id, 'stage', c.stage, 'currency', c.currency,
                          'amount_minor', c.amount_minor, 'supersedes', c.supersedes_id,
                          'verified', public.ledger_settlement_receipt_verified(c.id)) ORDER BY c.id), '[]'::jsonb)
                          FROM public.ledger_settlement_receipts c JOIN chain ON chain.id = c.id
                          LEFT JOIN public.ledger_settlements z ON z.provider = c.provider
                                                                AND z.provider_ref = c.settlement_ref),
            'final_rate', (SELECT jsonb_build_object('record', f.id, 'settled_inr_paise', f.settled_inr_paise)
                           FROM public.ledger_fx_settlements f WHERE f.donation_id = p_donation),
            'entries', (SELECT jsonb_agg(jsonb_build_object('entry', g.id, 'kind', g.entry_kind, 'component', g.component,
                                                            'amount_inr_paise', g.amount_inr_paise) ORDER BY g.id)
                        FROM public.ledger_entries g WHERE g.donation_id = p_donation))
            INTO o_evidence;
        o_sha256 := encode(sha256(convert_to(o_evidence::text, 'UTF8')), 'hex');
        o_event := CASE WHEN cardinality(o_reasons) = 0 THEN 'cleared' WHEN v_open THEN 'changed' ELSE 'placed' END;
        IF o_event = 'changed' AND (e.reasons, e.needs_evidence, e.evidence_sha256)
                                   = (o_reasons, o_needs_evidence, o_sha256) THEN
            RETURN;
        END IF;
        o_streamer_id := r.o_streamer_id;
        o_seq := COALESCE(e.seq, 0) + 1;
        o_since := CASE WHEN v_open THEN e.since END;  -- NULL: it starts with this row
        RETURN NEXT;
    END $$
"""


def _hash(row: str) -> str:
    """The SHA-256 of a row without its own; times as numbers, so no session setting changes it."""
    return (f"encode(sha256(convert_to(((to_jsonb({row}) - 'row_hash') || jsonb_build_object("
            f"'since', extract(epoch FROM {row}.since), 'recorded_at', extract(epoch FROM {row}.recorded_at)))::text, "
            "'UTF8')), 'hex')")


JUDGE_SQL = f"""
    CREATE FUNCTION public.ledger_fx_hold_judge(p_donation uuid, p_origin text, p_sources text[], p_batch bigint)
    RETURNS text LANGUAGE plpgsql {_DEFINER} AS $$
    -- the caller holds the history's lock
    DECLARE
        d record;
        v {EVENTS}%ROWTYPE;
    BEGIN
        SELECT * INTO d FROM public.ledger_fx_hold_due(p_donation);
        IF NOT FOUND THEN
            RETURN NULL;
        END IF;
        SELECT x.id, x.row_hash INTO v.id, v.prev_hash FROM {EVENTS} x ORDER BY x.id DESC LIMIT 1;
        v.id := COALESCE(v.id, 0) + 1;
        v.donation_id := p_donation;
        v.seq := d.o_seq;
        v.streamer_id := d.o_streamer_id;
        v.event := d.o_event;
        v.reasons := d.o_reasons;
        v.needs_evidence := d.o_needs_evidence;
        v.recorded_at := clock_timestamp();
        v.since := COALESCE(d.o_since, v.recorded_at);
        v.evidence := d.o_evidence;
        v.evidence_sha256 := d.o_sha256;
        v.origin := p_origin;
        v.sources := p_sources;
        v.batch_id := p_batch;
        v.recorded_by := session_user;
        v.txid := pg_current_xact_id()::text::bigint;
        v.row_hash := {_hash("v")};
        INSERT INTO {EVENTS} SELECT v.*;
        RETURN v.event;
    END $$
"""

NOTE_SQL = f"""
    CREATE FUNCTION public.ledger_fx_hold_note() RETURNS trigger LANGUAGE plpgsql {_DEFINER} AS $$
    BEGIN
        IF TG_TABLE_NAME = 'ledger_entries' THEN
            INSERT INTO {PENDING} (source, donation_id)
            SELECT DISTINCT TG_TABLE_NAME::text, n.donation_id FROM n WHERE {CONVERTED.format("n")};
        ELSIF TG_TABLE_NAME IN ('ledger_fx_settlements', 'ledger_fx_share_settlements') THEN
            INSERT INTO {PENDING} (source, donation_id) SELECT TG_TABLE_NAME::text, n.donation_id FROM n;
        ELSIF TG_TABLE_NAME IN ('ledger_settlement_lines', 'ledger_settlement_states') THEN
            INSERT INTO {PENDING} (source, provider, settlement_ref, batch_id)
            SELECT DISTINCT TG_TABLE_NAME::text, s.provider, s.provider_ref, n.batch_id
            FROM n JOIN public.ledger_settlements s ON s.id = n.settlement_id;
        ELSIF TG_TABLE_NAME = 'ledger_settlement_line_states' THEN
            INSERT INTO {PENDING} (source, provider, settlement_ref, batch_id)
            SELECT DISTINCT TG_TABLE_NAME::text, s.provider, s.provider_ref, n.batch_id
            FROM n JOIN public.ledger_settlement_lines l ON l.id = n.line_id
            JOIN public.ledger_settlements s ON s.id = l.settlement_id;
        ELSIF TG_TABLE_NAME = 'ledger_settlement_matches' THEN
            INSERT INTO {PENDING} (source, provider, settlement_ref)
            SELECT DISTINCT TG_TABLE_NAME::text, s.provider, s.provider_ref
            FROM n JOIN public.ledger_settlement_lines l ON l.id = n.line_id
            JOIN public.ledger_settlements s ON s.id = l.settlement_id;
        ELSIF TG_TABLE_NAME = 'ledger_settlements' THEN
            INSERT INTO {PENDING} (source, provider, settlement_ref, batch_id)
            SELECT TG_TABLE_NAME::text, n.provider, n.provider_ref, n.first_batch_id FROM n;
        ELSIF TG_TABLE_NAME = 'ledger_settlement_batches' THEN
            INSERT INTO {PENDING} (source, provider, settlement_ref, batch_id)
            SELECT TG_TABLE_NAME::text, n.provider, substr(n.label, 5), n.id FROM n WHERE starts_with(n.label, 'api:');
        ELSIF TG_TABLE_NAME = 'ledger_settlement_discrepancies' THEN
            INSERT INTO {PENDING} (source, provider, settlement_ref, batch_id)
            SELECT DISTINCT TG_TABLE_NAME::text, n.provider, n.settlement_ref, n.batch_id FROM n;
        ELSIF TG_TABLE_NAME = 'ledger_settlement_receipts' THEN
            INSERT INTO {PENDING} (source, provider, settlement_ref)  -- as 0122: all that the corrected receipts ever named
            WITH RECURSIVE chain (supersedes_id, provider, settlement_ref, reference) AS (
                SELECT n.supersedes_id, n.provider, n.settlement_ref, n.reference FROM n
                UNION ALL
                SELECT c.supersedes_id, c.provider, c.settlement_ref, c.reference
                FROM public.ledger_settlement_receipts c JOIN chain ON c.id = chain.supersedes_id)
            SELECT TG_TABLE_NAME::text, s.provider, s.provider_ref FROM public.ledger_settlements s
            WHERE EXISTS (SELECT 1 FROM chain WHERE chain.provider = s.provider AND (chain.settlement_ref = s.provider_ref
                OR chain.reference IN (SELECT u.utr FROM public.ledger_settlement_states u WHERE u.settlement_id = s.id)));
        ELSE
            RAISE EXCEPTION 'no rule for the donations of %', TG_TABLE_NAME;
        END IF;
        RETURN NULL;
    EXCEPTION WHEN query_canceled OR OTHERS THEN  -- as at the commit: one code for every failure to record
        RAISE EXCEPTION 'the hold history was not recorded (%)', SQLSTATE USING ERRCODE = '{FAILED}';
    END $$
"""

RECORD_SQL = f"""
    CREATE FUNCTION public.ledger_fx_hold_record() RETURNS trigger LANGUAGE plpgsql {_DEFINER} AS $$
    DECLARE
        v record;
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM {PENDING}) THEN
            RETURN NULL;  -- the first note of the transaction did all of them
        END IF;
        IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'settlement evidence is written at READ COMMITTED only';
        END IF;
        PERFORM {LOCK};  -- the last lock: every statement from here on sees what was committed before it was granted
        FOR v IN
            SELECT t.donation_id, array_agg(DISTINCT t.source) AS sources, max(t.batch_id) AS batch_id
            FROM (SELECT p.donation_id, p.source, p.batch_id FROM {PENDING} p WHERE p.donation_id IS NOT NULL
                  UNION
                  SELECT m.donation_id, p.source, p.batch_id FROM {PENDING} p
                  JOIN public.ledger_settlements s ON s.provider = p.provider AND s.provider_ref = p.settlement_ref
                  JOIN public.ledger_settlement_lines l ON l.settlement_id = s.id
                  JOIN public.ledger_settlement_matches m ON m.line_id = l.id
                  WHERE m.donation_id IS NOT NULL) t
            WHERE EXISTS (SELECT 1 FROM public.ledger_entries e WHERE e.donation_id = t.donation_id
                          AND {CONVERTED.format("e")})
            GROUP BY t.donation_id ORDER BY t.donation_id
        LOOP
            PERFORM public.ledger_fx_hold_judge(v.donation_id, 'change', v.sources, v.batch_id);
        END LOOP;
        DELETE FROM {PENDING};
        RETURN NULL;
    EXCEPTION WHEN query_canceled OR OTHERS THEN  -- raised again at once: the whole transaction is undone
        RAISE EXCEPTION 'the hold history was not recorded (%)', SQLSTATE USING ERRCODE = '{FAILED}';
    END $$
"""

RECORDED_SQL = f"""
    CREATE FUNCTION public.ledger_fx_recorded_holds(p_streamer uuid)
    RETURNS TABLE (o_donation_id uuid, o_since timestamptz, o_detail text)
    LANGUAGE sql STABLE {_DEFINER} AS $$
        SELECT e.donation_id, e.since, 'recorded hold: ' || array_to_string(e.reasons, ', ')
        FROM (SELECT DISTINCT ON (x.donation_id) x.donation_id, x.event, x.since, x.reasons
              FROM {EVENTS} x WHERE x.streamer_id = p_streamer ORDER BY x.donation_id, x.seq DESC) e
        WHERE e.event <> 'cleared'
          AND NOT EXISTS (SELECT 1 FROM public.ledger_fx_account_holds(p_streamer) h WHERE h.o_donation_id = e.donation_id)
    $$
"""
_LIVE = f"        FROM {_FX.HOLDS.replace('(uuid)', '(p_streamer)')} h\n"
BLOCKS_SQL = _once(_FX.BLOCKS_SQL, _LIVE, _LIVE + """\
        UNION ALL
        -- 0145: the hold the history still has open, where the calculation names none
        SELECT 'creator'::text, r.o_donation_id, 'fx_unreconciled'::text, r.o_since, r.o_detail
        FROM public.ledger_fx_recorded_holds(p_streamer) r
""")

_ALL = f"""(SELECT l.donation_id FROM public.ledger_entries l WHERE {CONVERTED.format("l")}
                 UNION SELECT x.donation_id FROM {EVENTS} x)"""

REASSESS_SQL = f"""
    CREATE FUNCTION public.ledger_fx_hold_reassess(p_origin text) RETURNS jsonb LANGUAGE plpgsql {_DEFINER} AS $$
    -- judges every converted donation again. It can add rows and nothing else.
    DECLARE
        v_id uuid;
        v_out text;
        v_counts jsonb := '{{"judged": 0, "placed": 0, "changed": 0, "cleared": 0}}'::jsonb;
    BEGIN
        IF p_origin IS NULL OR p_origin NOT IN ('installation', 'restore') THEN
            RAISE EXCEPTION 'the origin is installation or restore' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'the hold is judged at READ COMMITTED only' USING ERRCODE = 'invalid_transaction_state';
        END IF;
        PERFORM pg_catalog.pg_advisory_xact_lock_shared({_PAYOUT_LOCK}, 0);  -- the order of every other writer
        PERFORM {LOCK};
        FOR v_id IN SELECT a.donation_id FROM {_ALL} a ORDER BY a.donation_id LOOP
            v_out := public.ledger_fx_hold_judge(v_id, p_origin, ARRAY[]::text[], NULL);
            v_counts := jsonb_set(v_counts, '{{judged}}', to_jsonb((v_counts ->> 'judged')::bigint + 1));
            IF v_out IS NOT NULL THEN
                v_counts := jsonb_set(v_counts, ARRAY[v_out], to_jsonb((v_counts ->> v_out)::bigint + 1));
            END IF;
        END LOOP;
        RETURN v_counts;
    END $$
"""

GAPS_SQL = f"""
    CREATE FUNCTION public.ledger_fx_hold_gaps() RETURNS TABLE (o_donation_id uuid, o_gap text)
    LANGUAGE sql STABLE {_DEFINER} AS $$
        SELECT a.donation_id, 'not_recorded' FROM {_ALL} a CROSS JOIN LATERAL public.ledger_fx_hold_due(a.donation_id) d
        UNION ALL
        SELECT e.donation_id, 'broken_chain' FROM {EVENTS} e LEFT JOIN {EVENTS} b ON b.id = e.id - 1
        WHERE e.row_hash IS DISTINCT FROM {_hash("e")} OR e.prev_hash IS DISTINCT FROM b.row_hash
    $$
"""

ALERT_SQL = f"""
    CREATE FUNCTION public.ledger_fx_hold_alert() RETURNS void LANGUAGE plpgsql {_DEFINER} AS $$
    BEGIN
        BEGIN
            PERFORM set_config('lock_timeout', '2s', true);
            PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:alert-rate:{ALERT_KIND}', 0));
        EXCEPTION WHEN lock_not_available THEN
            NULL;  -- rather a second alert than none
        END;
        IF NOT EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.source = 'ledger'
                       AND a.created_at > clock_timestamp() - interval '1 hour' AND a.context ->> 'kind' = '{ALERT_KIND}') THEN
            INSERT INTO public.system_alerts (source, severity, message, context)
            VALUES ('ledger', 'critical', 'hold_history_not_recorded', jsonb_build_object('kind', '{ALERT_KIND}'));
        END IF;
    END $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        g text;
        t text;
        bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_FX.ROLES_SQL}] LOOP
            IF has_table_privilege(g, '{PENDING}', 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER') THEN
                bad := bad || format('%s on the notes', g);
            END IF;
            IF has_table_privilege(g, '{EVENTS}', 'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
               OR has_table_privilege(g, '{EVENTS}', 'SELECT') <> (g = '{READER}') THEN
                bad := bad || format('%s on the history', g);
            END IF;
            IF has_function_privilege(g, '{GAPS}', 'EXECUTE') <> (g = '{READER}') THEN
                bad := bad || format('%s EXECUTE the gaps', g);
            END IF;
            IF has_function_privilege(g, '{ALERT}', 'EXECUTE') <> (g IN ({", ".join(f"'{r}'" for r in ALERTERS)})) THEN
                bad := bad || format('%s EXECUTE the alert', g);
            END IF;
            FOREACH t IN ARRAY ARRAY[{", ".join(f"'{x}'" for x in OWNER_ONLY)}] LOOP
                IF has_function_privilege(g, t, 'EXECUTE') THEN
                    bad := bad || format('%s EXECUTE %s', g, t);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0145 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    for sql in TABLE_SQL:
        op.execute(sql)
    name = EVENTS.removeprefix("public.")
    op.execute(f"CREATE TRIGGER {name}_append_only BEFORE UPDATE OR DELETE ON {EVENTS} "
               "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(f"CREATE TRIGGER {name}_append_only_truncate BEFORE TRUNCATE ON {EVENTS} "
               "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(f"CREATE TRIGGER {name}_payout_fence AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON {EVENTS} "
               "FOR EACH STATEMENT EXECUTE FUNCTION public.payout_source_fence()")  # a payout reads it from here on
    op.execute(f"REVOKE ALL ON {EVENTS}, {PENDING} FROM {EVERYONE}")  # 0007's default privileges
    op.execute(f"GRANT SELECT ON {EVENTS} TO {READER}")
    for sql in (REASONS_SQL, DUE_SQL, JUDGE_SQL, NOTE_SQL, RECORD_SQL, RECORDED_SQL, REASSESS_SQL, GAPS_SQL, ALERT_SQL):
        op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(OWNER_ONLY)}, {GAPS}, {ALERT} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {ALERT} TO {', '.join(ALERTERS)}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {GAPS} TO {READER}")
    op.execute(BLOCKS_SQL)  # keeps its owner and grants
    for table in SOURCES:
        op.execute(f"CREATE TRIGGER {table.removeprefix('public.')}_hold_note AFTER INSERT ON {table} "
                   f"REFERENCING NEW TABLE AS n FOR EACH STATEMENT EXECUTE FUNCTION {NOTE}")
    op.execute(f"CREATE CONSTRAINT TRIGGER ledger_fx_hold_pending_record AFTER INSERT ON {PENDING} "
               f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {RECORD}")
    op.execute("SELECT public.ledger_fx_hold_reassess('installation')")  # no writer can be between: the triggers hold them off
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {EVENTS}) THEN
                RAISE EXCEPTION 'downgrade of 0145 refused: the history of a hold is recorded (rollback of a deployed '
                                'ledger is a restore)';
            END IF;
        END $$
    """)
    for table in SOURCES:
        op.execute(f"DROP TRIGGER {table.removeprefix('public.')}_hold_note ON {table}")
    op.execute(_FX.BLOCKS_SQL)
    op.execute(f"DROP TABLE {PENDING}, {EVENTS}")
    op.execute(f"DROP FUNCTION {GAPS}, {ALERT}, {', '.join(OWNER_ONLY)}")
    op.execute("DROP INDEX public.ledger_settlement_matches_donation_idx")
