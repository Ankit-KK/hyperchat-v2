"""A1 core: settlement FX at the actual evidenced settlement rate, gateway-agnostic (owner decision A1, 2026-12-13;
register K1, K2). SHADOW ONLY: nothing pays, and no creator or platform figure moves (D1, who bears the FX difference,
is not decided).

Revision ID: 0098  (assigned by the owner 2026-12-14)
Revises: 0097  (payout export; 0094 holds #345's settlement records)

* ledger_fx_settlements   one append-only record per recognized non-INR donation (UNIQUE donation_id; 0067's
                          ledger_entries_append_only, the owner too; hyperchat_readonly SELECT only). It keeps the
                          original currency and amount, the provisional INR and rate (the gross_recognized row's own
                          copy), the actual settled INR and rate, the difference (settled - provisional, any sign or 0)
                          and the evidence (its kind, the settlement line, the match, the settlement reference). THE
                          RECORD ITSELF MARKS THE DONATION SETTLED, a zero difference included: 0083 is not edited and
                          its fx_settlement_adjustment CHECK (amount_inr_paise <> 0) stays (K1).
* ledger_fx_settle(donation)
                          SECURITY DEFINER, EXECUTE the owner only. Under 0067's per-donation ledger lock (never #345's
                          'setl' lock), it reads the donation's gross_recognized row and its current #345 evidence: the
                          newest match of each line ever matched to the donation, kept only while it is still a
                          Razorpay PAYMENT line in INR matched to this gross row with class exact or fx_difference (the
                          provider says it is settled); the record cites that exact match. Settled INR = that line's GROSS: processing fees and tax are the line's own
                          columns and are never part of the difference (A1: HyperChat bears them from the 11 %). It
                          writes the record and, only when the difference is not 0, one fx_settlement_adjustment entry
                          (component fx, amount_minor 0, source_version = the record's id: 0067's ledger_entries_once
                          makes it once). Outcomes: settled, settled_zero, already_settled (a re-record with the same
                          values: no-op), refused_conflict (different values: nothing is overwritten, a critical
                          fx_settlement_conflict alert is written), refused_evidence_conflict (two lines disagree;
                          alerted), awaiting_evidence, awaiting_settlement_record (Stripe: only M-A4's international
                          settlement record will be its evidence, so a Stripe donation stays unsettled), out_of_scope
                          (INR), not_recognized.
* ledger_fx_settle_pending(max)
                          SECURITY DEFINER, EXECUTE the owner only: the batch walker. It reads each line's CURRENT
                          match, as settle does, and runs two bounded groups of at most max donations each: unsettled
                          Razorpay non-INR donations whose evidence agrees (settled), and donations whose evidence
                          disagrees or whose record no longer matches newer evidence (drift after settlement:
                          refused and alerted, never overwritten). A donation alerted in the last day is skipped, so
                          a stuck donation never starves the rest. (Granting it to the poster is a follow-up once
                          M-LB1 is merged.)
* ledger_fx_unsettled(streamer, as_of)
                          re-rendered (same signature, owner-only as before): EVERY recognized non-INR donation on BOTH
                          gateways (each non-INR gross_recognized row, K2) without a settlement record by as_of. Callers
                          today: #345's ledger_settlement_status. 0090's exclusion and #342's readers do not call it and
                          are not touched; 0075's figures never read the fx component.

A self-check refuses unless the grants are exactly these. Downgrade refuses while any record exists, and restores
0083's ledger_fx_unsettled.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "0098"
down_revision = "0097"
branch_labels = None
depends_on = None


def _load(name: str) -> types.ModuleType:
    (path,) = pathlib.Path(__file__).parent.glob(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.name[:4]}_for_0098", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUNTIME = _load("0088_*.py").RUNTIME  # every runtime role (L-R1)
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))
_W7 = _load("0083_*.py")
LOCK_SPACE = _load("0067_*.py").LOCK_SPACE  # 'ledg': the ledger's per-donation advisory lock
TABLE = "public.ledger_fx_settlements"
SETTLE = "public.ledger_fx_settle(uuid)"
PENDING = "public.ledger_fx_settle_pending(integer)"
UNSETTLED = _W7.UNSETTLED  # public.ledger_fx_unsettled(uuid, timestamp with time zone)
FX_KIND = _W7.FX_KIND
ALERT_KIND = "fx_settlement_conflict"  # app.alerts.DB_ONLY_KINDS
EVIDENCE = "razorpay_settlement_line"  # M-A4 adds the Stripe international settlement record's kind

TABLE_SQL = f"""
    CREATE TABLE {TABLE} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        donation_id uuid NOT NULL UNIQUE,  -- one record per donation: the settled marker
        streamer_id uuid NOT NULL,
        provider text NOT NULL CHECK (provider IN ('razorpay', 'stripe')),
        currency character(3) NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$' AND currency <> 'INR'),
        amount_minor bigint NOT NULL CHECK (amount_minor > 0),            -- the original foreign amount, never changed
        provisional_inr_paise bigint NOT NULL CHECK (provisional_inr_paise > 0),
        provisional_rate numeric(14,6) NOT NULL CHECK (provisional_rate > 0),  -- the row's rate, else INR / amount
        settled_inr_paise bigint NOT NULL CHECK (settled_inr_paise > 0),  -- the provider's settled GROSS, never net
        actual_rate numeric(18,8) NOT NULL CHECK (actual_rate > 0),
        difference_paise bigint NOT NULL,
        gross_entry_id bigint NOT NULL UNIQUE,  -- the gross_recognized row (no FK: append-only, as 0083)
        evidence_kind text NOT NULL CHECK (evidence_kind IN ('{EVIDENCE}')),
        evidence_line_id bigint NOT NULL REFERENCES public.ledger_settlement_lines (id),
        evidence_match_id bigint NOT NULL REFERENCES public.ledger_settlement_matches (id),
        evidence_ref text NOT NULL CHECK (char_length(evidence_ref) BETWEEN 1 AND 80),
        recorded_at timestamptz NOT NULL DEFAULT now(),
        recorded_by text NOT NULL DEFAULT session_user,
        CHECK (difference_paise = settled_inr_paise - provisional_inr_paise),
        CHECK (actual_rate = round(settled_inr_paise::numeric / amount_minor, 8)),
        CHECK (evidence_kind <> '{EVIDENCE}' OR provider = 'razorpay')
    )
"""

SETTLE_SQL = f"""
    CREATE FUNCTION public.ledger_fx_settle(p_donation uuid) RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        g record;
        e record;
        r record;
        v_n integer;
        v_values integer;
        v_id bigint;
        v_diff bigint;
        v_gross bigint;
        v_match bigint;
    BEGIN
        IF p_donation IS NULL THEN
            RAISE EXCEPTION 'a donation is required' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        -- 0067's per-donation lock: serialises with the posters (recognition, reversals) and a second settle
        PERFORM pg_catalog.pg_advisory_xact_lock({LOCK_SPACE}, pg_catalog.hashtext(p_donation::text));
        SELECT l.id, l.streamer_id, l.currency, l.amount_minor, l.amount_inr_paise, l.provider, l.account,
               l.provider_payment_id, l.exchange_rate_id, l.exchange_rate_inr, l.rule_digest INTO g
            FROM public.ledger_entries l WHERE l.donation_id = p_donation AND l.entry_kind = 'gross_recognized';
        IF NOT FOUND THEN
            RETURN 'not_recognized';
        ELSIF g.currency = 'INR' THEN
            RETURN 'out_of_scope';
        ELSIF g.provider <> 'razorpay' THEN
            RETURN 'awaiting_settlement_record';  -- Stripe: M-A4's record is its only evidence
        END IF;
        -- the current evidence: of every line ever matched to this donation, the line's NEWEST match (across all
        -- donations), kept only when it is still this gross row's settled INR payment match. One statement: the
        -- record cites exactly the match it settled on (its id is carried out, never looked up again).
        SELECT count(*), count(DISTINCT x.gross_minor), min(x.line_id), min(x.gross_minor),
               (array_agg(x.id ORDER BY x.line_id))[1]
            INTO v_n, v_values, v_id, v_gross, v_match FROM (
            SELECT DISTINCT ON (m.line_id) m.id, m.line_id, m.donation_id, m.class, m.ledger_entry_id, sl.gross_minor,
                   sl.currency, sl.kind
            FROM public.ledger_settlement_matches m JOIN public.ledger_settlement_lines sl ON sl.id = m.line_id
            WHERE m.line_id IN (SELECT o.line_id FROM public.ledger_settlement_matches o WHERE o.donation_id = p_donation)
            ORDER BY m.line_id, m.id DESC) x
        WHERE x.donation_id = p_donation AND x.kind = 'payment' AND x.currency = 'INR'
          AND x.class IN ('exact', 'fx_difference') AND x.ledger_entry_id = g.id;
        SELECT f.id, f.settled_inr_paise, f.provisional_inr_paise, f.amount_minor, f.currency INTO r
            FROM public.ledger_fx_settlements f WHERE f.donation_id = p_donation;
        IF FOUND THEN  -- never overwritten: the same values are a no-op, any different value is refused and alerted
            IF (r.provisional_inr_paise, r.amount_minor, r.currency) = (g.amount_inr_paise, g.amount_minor, g.currency)
               AND (v_n = 0 OR (v_values = 1 AND v_gross = r.settled_inr_paise)) THEN
                RETURN 'already_settled';
            END IF;
            IF NOT EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.context ->> 'kind' = '{ALERT_KIND}'
                           AND a.context ->> 'donation_id' = p_donation::text AND a.message = 'refused_conflict'
                           AND a.created_at > now() - interval '1 day') THEN  -- once per donation and reason per day
                INSERT INTO public.system_alerts (source, severity, message, context)
                    VALUES ('ledger', 'critical', 'refused_conflict',
                            jsonb_build_object('kind', '{ALERT_KIND}', 'donation_id', p_donation::text,
                                               'record_id', r.id::text));
            END IF;
            RETURN 'refused_conflict';
        ELSIF v_n = 0 THEN
            RETURN 'awaiting_evidence';
        ELSIF v_values > 1 THEN  -- two settled lines disagree: nothing is guessed
            -- the walker retries this donation every pass: once per donation and reason per day, as 0075
            IF NOT EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.context ->> 'kind' = '{ALERT_KIND}'
                           AND a.context ->> 'donation_id' = p_donation::text
                           AND a.message = 'refused_evidence_conflict' AND a.created_at > now() - interval '1 day') THEN
                INSERT INTO public.system_alerts (source, severity, message, context)
                    VALUES ('ledger', 'critical', 'refused_evidence_conflict',
                            jsonb_build_object('kind', '{ALERT_KIND}', 'donation_id', p_donation::text));
            END IF;
            RETURN 'refused_evidence_conflict';
        END IF;
        SELECT sl.id AS line_id, sl.gross_minor, s.provider_ref INTO e
            FROM public.ledger_settlement_lines sl JOIN public.ledger_settlements s ON s.id = sl.settlement_id
            WHERE sl.id = v_id;
        v_diff := e.gross_minor - g.amount_inr_paise;  -- settled GROSS minus provisional: fees and tax never enter it
        INSERT INTO public.ledger_fx_settlements (donation_id, streamer_id, provider, currency, amount_minor,
                provisional_inr_paise, provisional_rate, settled_inr_paise, actual_rate, difference_paise,
                gross_entry_id, evidence_kind, evidence_line_id, evidence_match_id, evidence_ref)
            VALUES (p_donation, g.streamer_id, g.provider, g.currency, g.amount_minor, g.amount_inr_paise,
                    COALESCE(g.exchange_rate_inr, round(g.amount_inr_paise::numeric / g.amount_minor, 6)),
                    e.gross_minor, round(e.gross_minor::numeric / g.amount_minor, 8), v_diff,
                    g.id, '{EVIDENCE}', e.line_id, v_match, e.provider_ref)
            RETURNING id INTO v_id;
        IF v_diff = 0 THEN
            RETURN 'settled_zero';  -- the record alone is the settled marker (K1)
        END IF;
        INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, amount_minor,
                amount_inr_paise, provider, account, provider_payment_id, exchange_rate_id, exchange_rate_inr,
                source_version, rule_digest)
            VALUES (p_donation, g.streamer_id, '{FX_KIND}', 'fx', g.currency, 0, v_diff, g.provider, g.account,
                    g.provider_payment_id, g.exchange_rate_id, g.exchange_rate_inr, v_id, g.rule_digest);
        RETURN 'settled';
    END $$
"""

PENDING_SQL = f"""
    CREATE FUNCTION public.ledger_fx_settle_pending(p_max integer) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        d uuid;
        v_out text;
        v_counts jsonb := '{{}}'::jsonb;
    BEGIN
        IF p_max IS NULL OR p_max < 1 OR p_max > 1000 THEN
            RAISE EXCEPTION 'max is between 1 and 1000' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        -- Candidates come from each line's CURRENT match (as settle reads it), in two bounded groups, so a donation
        -- that cannot settle never holds back the ones behind it:
        --   settle:  no record yet and its current evidence agrees on one value (each of these leaves the set);
        --   alert:   evidence that disagrees, or a record whose current evidence now differs (drift after
        --            settlement); settle refuses and alerts, never overwrites. A donation alerted in the last day is
        --            skipped, so the next ones are reached and each is re-alerted daily (settle's own dedupe window).
        FOR d IN
            WITH cur AS (
                SELECT DISTINCT ON (m.line_id) m.class, m.ledger_entry_id, sl.gross_minor, sl.currency, sl.kind
                FROM public.ledger_settlement_matches m JOIN public.ledger_settlement_lines sl ON sl.id = m.line_id
                ORDER BY m.line_id, m.id DESC),
            ev AS (
                SELECT c.ledger_entry_id, count(DISTINCT c.gross_minor) AS n_values, min(c.gross_minor) AS gross
                FROM cur c WHERE c.kind = 'payment' AND c.currency = 'INR' AND c.class IN ('exact', 'fx_difference')
                GROUP BY c.ledger_entry_id),
            cand AS (
                SELECT g.id, g.donation_id, ev.n_values, ev.gross, f.id AS record_id, f.settled_inr_paise AS recorded
                FROM ev JOIN public.ledger_entries g ON g.id = ev.ledger_entry_id
                LEFT JOIN public.ledger_fx_settlements f ON f.donation_id = g.donation_id
                WHERE g.entry_kind = 'gross_recognized' AND g.currency <> 'INR' AND g.provider = 'razorpay')
            (SELECT c.donation_id FROM cand c WHERE c.record_id IS NULL AND c.n_values = 1 ORDER BY c.id LIMIT p_max)
            UNION ALL
            (SELECT c.donation_id FROM cand c
             WHERE (c.n_values > 1 OR (c.record_id IS NOT NULL AND c.gross <> c.recorded))
               AND NOT EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.context ->> 'kind' = '{ALERT_KIND}'
                               AND a.context ->> 'donation_id' = c.donation_id::text
                               AND a.created_at > now() - interval '1 day')
             ORDER BY c.id LIMIT p_max)
        LOOP
            v_out := public.ledger_fx_settle(d);
            v_counts := jsonb_set(v_counts, ARRAY[v_out], to_jsonb(COALESCE((v_counts ->> v_out)::integer, 0) + 1));
        END LOOP;
        RETURN v_counts;
    END $$
"""

UNSETTLED_SQL = f"""
    CREATE OR REPLACE FUNCTION public.ledger_fx_unsettled(p_streamer uuid, p_as_of timestamptz)
    RETURNS TABLE (o_donation_id uuid, o_currency character(3), o_provisional_inr_paise bigint)
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        -- L-FX-1 (A1, K2): every recognized non-INR donation, Razorpay and Stripe, until its settlement record exists
        SELECT g.donation_id, g.currency, g.amount_inr_paise FROM public.ledger_entries g
        WHERE g.streamer_id = p_streamer AND g.entry_kind = 'gross_recognized' AND g.currency <> 'INR'
          AND g.posted_at <= p_as_of
          AND NOT EXISTS (SELECT 1 FROM public.ledger_fx_settlements f WHERE f.donation_id = g.donation_id
                          AND f.recorded_at <= p_as_of)
        ORDER BY g.donation_id
    $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        bad text[] := '{{}}';
        r record;
    BEGIN
        FOR r IN SELECT a.rolname FROM pg_catalog.pg_roles a
                 WHERE a.rolname <> current_user AND NOT a.rolsuper AND a.rolname NOT LIKE 'pg\\_%' LOOP
            IF has_table_privilege(r.rolname, '{TABLE}', 'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
               OR has_table_privilege(r.rolname, '{TABLE}', 'SELECT') <> (r.rolname = 'hyperchat_readonly') THEN
                bad := bad || format('%s on the settlement records', r.rolname);
            END IF;
            IF has_function_privilege(r.rolname, '{SETTLE}', 'EXECUTE')
               OR has_function_privilege(r.rolname, '{PENDING}', 'EXECUTE')
               OR has_function_privilege(r.rolname, '{UNSETTLED}', 'EXECUTE') THEN
                bad := bad || format('%s EXECUTE an FX settlement function', r.rolname);
            END IF;
        END LOOP;
        IF has_function_privilege('public', '{SETTLE}', 'EXECUTE') OR has_function_privilege('public', '{PENDING}', 'EXECUTE')
           OR has_function_privilege('public', '{UNSETTLED}', 'EXECUTE') THEN
            bad := bad || 'PUBLIC EXECUTE'::text;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_proc p
                   WHERE p.oid IN ('{SETTLE}'::regprocedure, '{PENDING}'::regprocedure, '{UNSETTLED}'::regprocedure)
                     AND p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp']) THEN
            bad := bad || 'a function without search_path = pg_catalog, pg_temp'::text;
        END IF;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0098 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(TABLE_SQL)
    op.execute(f"CREATE INDEX ledger_fx_settlements_streamer_idx ON {TABLE} (streamer_id)")
    op.execute(f"CREATE TRIGGER ledger_fx_settlements_append_only BEFORE UPDATE OR DELETE ON {TABLE} "
               "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(f"CREATE TRIGGER ledger_fx_settlements_append_only_truncate BEFORE TRUNCATE ON {TABLE} "
               "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    for sql in (SETTLE_SQL, PENDING_SQL, UNSETTLED_SQL):
        op.execute(sql)
    op.execute(f"REVOKE ALL ON {TABLE} FROM {EVERYONE}")  # 0007's default privileges
    op.execute(f"GRANT SELECT ON {TABLE} TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {SETTLE}, {PENDING}, {UNSETTLED} FROM {EVERYONE}")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {TABLE}) THEN
                RAISE EXCEPTION 'downgrade of 0098 refused: settlement FX records exist (rollback of a deployed ledger '
                                'is a restore)';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {PENDING}, {SETTLE}")
    # 0083's body again (same signature, so its owner-only ACL is kept)
    op.execute(_W7.UNSETTLED_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
    op.execute(f"DROP TABLE {TABLE}")
