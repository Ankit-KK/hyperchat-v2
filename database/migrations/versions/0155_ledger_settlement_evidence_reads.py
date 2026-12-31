"""Settlement lines: whether the provider reported each fee and tax; an admin read of fees and holds; discrepancy
currencies.

Revision ID: 0155
Revises: 0154

Each settlement line says whether the provider reported its fee and its tax: a BLANK cell is stored as 0 (`blank_zero`)
and marked as not reported, and so is Stripe's tax, because its report has no tax column. Nothing calculated
reads fee_minor or tax_minor (the matcher, FX records and reconciliation use gross and net), and that stays so.

* ledger_settlement_lines + fee_reported, tax_reported (boolean, nullable). Written by both line inserts from the
  parser's own record of whether the cell was present: true = reported (0 included), false = not reported (the stored
  minor value is then 0, a CHECK says so, and no read returns it). NULL = stored before 0155: unverified, never
  backfilled. Lines stay immutable: a later report of the same line never changes them, so a report that omits a field
  never erases one that had it (a differing amount is still refused whole as a line_conflict, as before).
* ledger_settlement_row_ok (0094, re-rendered): both keys are required JSON booleans, and an unreported value must be 0.
* ledger_settlement_import (as 0124 replaced it) and ledger_settlement_sync_apply (0099, as 0122 replaced it), re-rendered:
  the line insert writes the two flags. sync_apply also writes the discrepancy currencies below; nothing else in its body
  changes. The import keeps 0124's recorded owner, its passkey and that approval's own live session, checked after every
  other lock and directly before the first write, and 0124's rule that a file changes no line state of a settlement the
  provider's API has read. It says at its start, too, that it runs at READ COMMITTED only.
* ledger_settlement_discrepancies + reported_currency, computed_currency (nullable), written when the row is made:
      total_mismatch          both amounts are in the settlement's currency (p_currency, checked against every line)
      unmatched, unexplained  both amounts are 0094's *_inr_paise: INR
      line_conflict           computed_minor is a COUNT of lines: no currency, ever (CHECK)
      every other code        no amount: no currency
  Rows made before 0155 keep NULL: the list says "unknown" for an amount without a recorded currency.
* ledger_settlement_discrepancies_list (0099): DROP and CREATE (new result columns), same grant (hyperchat_app):
  + reported_currency, computed_currency, amount_kind (money, count, none), currency_status (recorded, unknown,
  not_applicable).
* ledger_admin_settlement_lines(actor, provider, settlement_ref, limit, offset): new, 0093's style (STABLE definer,
  EXECUTE hyperchat_app). Nothing is read unless p_actor is an active administrator with a live session: 0122's
  admin_session_present (as 0154), with its limits, at READ COMMITTED only. Per line, by id: gross, net, and fee and tax each as
  {minor, status}:
      reported                  the provider's value (0 included)
      not_reported_by_provider  minor null; also Stripe's tax on every line, old or new: never assumed 0
      unverified_historical     stored before 0155: minor null; the stored value (a blank was stored as 0) is
                                given apart as unverified_stored_minor, never as minor
  provider_hold: the newest state that reported on_hold (a later state that omits it does not erase it), status
  on_hold / not_on_hold / not_reported_by_provider; reason always null with reason_status not_reported_by_provider
  (neither provider gives one). hyperchat_hold: for the line's matched donation, status held while one of these answers:
      payout_blocks_in_force(creator, now())  every block of the whole account (scope creator), whichever donation caused
                                              it and without naming that one, and this donation's own blocks;
                                              stopped_by_another_donation when a block of another donation keeps the
                                              account out of a payout batch: no id, no reason
      ledger_payout_donations (0123)          its o_held, the payout figures' own rule: donation_not_approved, or
                                              withheld_by_payout_rule for its other causes (a payment hold or an open
                                              dispute, a final rate not recorded yet, no answer)
      agency_commission_block_reason          scope agency_commission. Its unknown_accrual means "no accrual": silent for a
                                              donation without agency commission, commission_record_missing when the
                                              ledger has a commission entry
  no matched donation = status no_linked_donation with reasons null, never [].
  Totals per currency over the whole settlement: a fee or tax total only when every line's value is reported, else
  null with the counts per status. payout_gate: payment_payout_gate() for this provider. It releases, changes and
  calls nothing that writes.

The downgrade restores 0094's, 0122's and 0124's bodies and 0099's list, and drops the reader and the four columns (data in them is
lost; no other row changes).
"""

import importlib.util
import pathlib

from alembic import op

revision = "0155"
down_revision = "0154"
branch_labels = None
depends_on = None


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:12]}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(sql: str, old: str, new: str, count: int = 1) -> str:
    assert sql.count(old) == count, (old, sql.count(old))
    return sql.replace(old, new)


def _replace_fn(sql: str) -> str:
    return _once(sql, "CREATE FUNCTION ", "CREATE OR REPLACE FUNCTION ")


_HERE = pathlib.Path(__file__).parent
_S = _load(_HERE / "0094_ledger_settlement_records.py")
_SYNC = _load(_HERE / "0099_settlement_sync.py")
_FX = _load(_HERE / "0122_ledger_fx_final_shares.py")
_HELD = _load(_HERE / "0123_ledger_held_funds.py")
_OWNER = _load(_HERE / "0124_settlement_owner_records.py")
_ROLES = _load(_HERE.parent / "runtime_roles.py")
# the reader's session check is 0122's admin_session_present; only READ COMMITTED lets it see a session ended since then
READ_AT_READ_COMMITTED = """IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'an administrator read runs at READ COMMITTED only' USING ERRCODE = 'invalid_transaction_state';
        END IF;"""
EVERYONE = _ROLES.everyone()
ROLES_SQL = ", ".join(f"'{r}'" for r in (*_ROLES.ALL_RUNTIME, "public"))
READER = "public.ledger_admin_settlement_lines(uuid, text, text, integer, integer)"
LIST = _SYNC.DISCREPANCIES_LIST  # public.ledger_settlement_discrepancies_list(text)

# Both for a function that writes on a passkey approval (owner 2026-12-23): the first at its start (the import below), the
# second (0156 uses it; the import has 0124's ledger_settlement_owner_grant for it) directly before its first write, after every other lock and check. The session is the approval's own, never another one of the
# same administrator. The two share locks conflict with every revocation, role change and deactivation, and the check is
# a statement of its own, so it reads what was committed while they were waited for. clock_timestamp(): an expiry during
# such a wait counts too.
READ_COMMITTED = """IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'an action approved with a passkey runs at READ COMMITTED only'
                USING ERRCODE = 'invalid_transaction_state';
        END IF;"""


def same_session(refuse: str) -> str:
    """Needs v_actor and v_session, the user and session of the claimed grant."""
    return f"""PERFORM 1 FROM public.users u WHERE u.id = v_actor FOR SHARE;
        PERFORM 1 FROM public.sessions live WHERE live.id = v_session FOR SHARE;
        IF NOT EXISTS (SELECT 1 FROM public.users u JOIN public.sessions live ON live.user_id = u.id
                       WHERE u.id = v_actor AND live.id = v_session AND u.role = 'admin' AND u.is_active
                         AND live.revoked_at IS NULL AND live.idle_expires_at > pg_catalog.clock_timestamp()
                         AND live.absolute_expires_at > pg_catalog.clock_timestamp()) THEN
            {refuse}
        END IF;"""


COLUMNS_SQL = """
    ALTER TABLE public.ledger_settlement_lines
        ADD COLUMN fee_reported boolean,
        ADD COLUMN tax_reported boolean,
        ADD CONSTRAINT ledger_settlement_lines_fee_unreported_zero CHECK (fee_reported IS DISTINCT FROM false OR fee_minor = 0),
        ADD CONSTRAINT ledger_settlement_lines_tax_unreported_zero CHECK (tax_reported IS DISTINCT FROM false OR tax_minor = 0);
    ALTER TABLE public.ledger_settlement_discrepancies
        ADD COLUMN reported_currency character(3) CHECK (reported_currency ~ '^[A-Z]{3}$'),
        ADD COLUMN computed_currency character(3) CHECK (computed_currency ~ '^[A-Z]{3}$'),
        ADD CONSTRAINT ledger_settlement_discrepancies_reported_currency_amount
            CHECK (reported_currency IS NULL OR (reported_minor IS NOT NULL AND code <> 'line_conflict')),
        ADD CONSTRAINT ledger_settlement_discrepancies_computed_currency_amount
            CHECK (computed_currency IS NULL OR (computed_minor IS NOT NULL AND code <> 'line_conflict'));
"""
COLUMNS_DOWN_SQL = """
    ALTER TABLE public.ledger_settlement_discrepancies
        DROP CONSTRAINT ledger_settlement_discrepancies_computed_currency_amount,
        DROP CONSTRAINT ledger_settlement_discrepancies_reported_currency_amount,
        DROP COLUMN computed_currency, DROP COLUMN reported_currency;
    ALTER TABLE public.ledger_settlement_lines
        DROP CONSTRAINT ledger_settlement_lines_tax_unreported_zero,
        DROP CONSTRAINT ledger_settlement_lines_fee_unreported_zero,
        DROP COLUMN tax_reported, DROP COLUMN fee_reported;
"""

# ── row validation: both flags required; an unreported value is stored as 0 and never read as one ──
OLD_ROW_OK = _replace_fn(_S.ROW_OK_SQL)
ROW_OK = _once(OLD_ROW_OK, "'provider_status', 'available_on', 'settled_at')) THEN",
               "'provider_status', 'available_on', 'settled_at', 'fee_reported', 'tax_reported')) THEN")
ROW_OK = _once(ROW_OK, "        g := (e ->> 'gross_minor')::bigint;", """\
        IF NOT COALESCE(jsonb_typeof(e -> 'fee_reported') = 'boolean' AND jsonb_typeof(e -> 'tax_reported') = 'boolean',
                        false) THEN
            RETURN false;  -- 0130: whether the provider reported each value is always said, never assumed
        END IF;
        IF (NOT (e ->> 'fee_reported')::boolean AND (e ->> 'fee_minor')::bigint <> 0)
           OR (NOT (e ->> 'tax_reported')::boolean AND (e ->> 'tax_minor')::bigint <> 0) THEN
            RETURN false;
        END IF;
        g := (e ->> 'gross_minor')::bigint;""")

# ── the two line inserts write the flags ──
_COLS = "exchange_rate, occurred_at)"
_FLAG_COLS = "exchange_rate, occurred_at, fee_reported, tax_reported)"
_VALS = "(x.e ->> 'occurred_at')::timestamptz\n"
_FLAG_VALS = "(x.e ->> 'occurred_at')::timestamptz, (x.e ->> 'fee_reported')::boolean, (x.e ->> 'tax_reported')::boolean\n"
OLD_IMPORT = _OWNER.IMPORT_SQL  # 0124's text (already CREATE OR REPLACE): the owner's approval, the API's state first
IMPORT = _once(_once(OLD_IMPORT, _COLS, _FLAG_COLS), _VALS, _FLAG_VALS)
IMPORT = _once(IMPORT, "    BEGIN\n", f"    BEGIN\n        {READ_COMMITTED}\n")

OLD_APPLY = _FX.SYNC_SQL  # 0122's text (already CREATE OR REPLACE)
APPLY = _once(_once(OLD_APPLY, "customer_facing_currency, exchange_rate, occurred_at)",
                    "customer_facing_currency, exchange_rate, occurred_at, fee_reported, tax_reported)"), _VALS, _FLAG_VALS)
# ── discrepancy currencies, at the write ──
_HEAD = """INSERT INTO public.ledger_settlement_discrepancies (provider, settlement_ref, line_ref, code, reported_minor, computed_minor,
                                            run_id, batch_id)
        VALUES (v_provider, p_ref, NULL, v_code, v_reported, v_computed, p_run, v_batch) ON CONFLICT DO NOTHING;"""
APPLY = _once(APPLY, _HEAD, """INSERT INTO public.ledger_settlement_discrepancies (provider, settlement_ref, line_ref, code, reported_minor, computed_minor,
                                            run_id, batch_id, reported_currency, computed_currency)
        VALUES (v_provider, p_ref, NULL, v_code, v_reported, v_computed, p_run, v_batch,
                CASE WHEN v_code = 'total_mismatch' AND v_reported IS NOT NULL THEN p_currency END,
                CASE WHEN v_code = 'total_mismatch' AND v_computed IS NOT NULL THEN p_currency END) ON CONFLICT DO NOTHING;""",
              count=6)
APPLY = _once(APPLY, """                                                computed_minor, run_id, batch_id)
            VALUES (v_provider, p_ref, v_line.line_ref, v_line.class, v_line.settled_inr_paise, v_line.expected_inr_paise, p_run, v_batch)""",
              """                                                computed_minor, run_id, batch_id, reported_currency, computed_currency)
            VALUES (v_provider, p_ref, v_line.line_ref, v_line.class, v_line.settled_inr_paise, v_line.expected_inr_paise, p_run, v_batch,
                    CASE WHEN v_line.settled_inr_paise IS NOT NULL THEN 'INR' END,
                    CASE WHEN v_line.expected_inr_paise IS NOT NULL THEN 'INR' END)""")

OLD_LIST = _SYNC.DISCREPANCIES_LIST_SQL
LIST_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_discrepancies_list(p_provider text)
    RETURNS TABLE (o_id bigint, o_provider text, o_settlement_ref text, o_line_ref text, o_code text,
                   o_reported_minor bigint, o_computed_minor bigint, o_detected_at timestamptz,
                   o_reported_currency text, o_computed_currency text, o_amount_kind text, o_currency_status text)
    LANGUAGE sql STABLE {_SYNC.SEC} AS $$
        SELECT d.id, d.provider, d.settlement_ref, d.line_ref, d.code, d.reported_minor, d.computed_minor, d.detected_at,
               d.reported_currency::text, d.computed_currency::text, k.kind,
               CASE WHEN k.kind <> 'money' THEN 'not_applicable'
                    WHEN (d.reported_minor IS NULL OR d.reported_currency IS NOT NULL)
                         AND (d.computed_minor IS NULL OR d.computed_currency IS NOT NULL) THEN 'recorded'
                    ELSE 'unknown' END  -- a 0099 row: an amount whose currency was not recorded
        FROM public.ledger_settlement_discrepancies d
        CROSS JOIN LATERAL (SELECT CASE WHEN d.code = 'line_conflict' THEN 'count'
                                        WHEN d.reported_minor IS NULL AND d.computed_minor IS NULL THEN 'none'
                                        ELSE 'money' END AS kind) k
        WHERE p_provider IS NULL OR d.provider = p_provider
        ORDER BY d.id DESC LIMIT 1000
    $$
"""

# ── the admin read: fees and tax with their evidence, provider and HyperChat holds, totals per currency ──
_FEE = """CASE WHEN l.fee_reported THEN 'reported' WHEN NOT l.fee_reported THEN 'not_reported_by_provider'
                         ELSE 'unverified_historical' END"""
_TAX = """CASE WHEN l.tax_reported THEN 'reported' WHEN NOT l.tax_reported THEN 'not_reported_by_provider'
                         WHEN s.provider = 'stripe' THEN 'not_reported_by_provider'  -- no tax column, ever
                         ELSE 'unverified_historical' END"""
READER_SQL = f"""
    CREATE FUNCTION public.ledger_admin_settlement_lines(p_actor uuid, p_provider text, p_ref text, p_limit integer,
                                                         p_offset integer)
    RETURNS TABLE (o_result text, o_data jsonb)
    LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        v_sid bigint;
    BEGIN
        {READ_AT_READ_COMMITTED}
        IF NOT public.admin_session_present(p_actor) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::jsonb; RETURN;
        END IF;
        IF p_provider IS NULL OR p_provider NOT IN ('razorpay', 'stripe') OR p_ref IS NULL
           OR p_ref !~ '^[A-Za-z0-9_]{{1,80}}$' OR p_limit IS NULL OR p_limit < 1 OR p_limit > 200
           OR p_offset IS NULL OR p_offset < 0 OR p_offset > 100000 THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::jsonb; RETURN;
        END IF;
        SELECT s.id INTO v_sid FROM public.ledger_settlements s WHERE s.provider = p_provider AND s.provider_ref = p_ref;
        IF v_sid IS NULL THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::jsonb; RETURN;
        END IF;
        RETURN QUERY
        WITH lines AS (
            SELECT l.*, {_FEE} AS fee_status, {_TAX} AS tax_status
            FROM public.ledger_settlement_lines l JOIN public.ledger_settlements s ON s.id = l.settlement_id
            WHERE l.settlement_id = v_sid
        ), page AS (
            SELECT l.*,
                   (SELECT m.donation_id FROM public.ledger_settlement_matches m WHERE m.line_id = l.id
                    ORDER BY m.id DESC LIMIT 1) AS donation_id,
                   (SELECT t.on_hold FROM public.ledger_settlement_line_states t WHERE t.line_id = l.id
                    AND t.on_hold IS NOT NULL ORDER BY t.id DESC LIMIT 1) AS on_hold,
                   (SELECT t.observed_at FROM public.ledger_settlement_line_states t WHERE t.line_id = l.id
                    AND t.on_hold IS NOT NULL ORDER BY t.id DESC LIMIT 1) AS hold_observed_at,
                   (SELECT t.provider_status FROM public.ledger_settlement_line_states t WHERE t.line_id = l.id
                    AND t.provider_status IS NOT NULL ORDER BY t.id DESC LIMIT 1) AS provider_status,
                   (SELECT t.available_on FROM public.ledger_settlement_line_states t WHERE t.line_id = l.id
                    AND t.available_on IS NOT NULL ORDER BY t.id DESC LIMIT 1) AS available_on
            FROM lines l ORDER BY l.id LIMIT p_limit OFFSET p_offset
        ), rule AS MATERIALIZED (  -- 0123's own answer per donation, asked once per creator
            SELECT b.o_donation_id, b.o_held
            FROM (SELECT DISTINCT d.streamer_id FROM page p JOIN public.donations d ON d.id = p.donation_id) c
            CROSS JOIN LATERAL public.ledger_payout_donations(c.streamer_id, now()) b
        ), stops AS MATERIALIZED (  -- every block of each account, asked once per creator
            SELECT c.streamer_id AS creator, b.*
            FROM (SELECT DISTINCT d.streamer_id FROM page p JOIN public.donations d ON d.id = p.donation_id) c
            CROSS JOIN LATERAL public.payout_blocks_in_force(c.streamer_id, now()) b
        ), held AS (
            SELECT p.id, d.streamer_id,
                   (SELECT jsonb_agg(jsonb_build_object('source', 'hyperchat', 'scope', i.scope, 'reason', i.reason,
                                                        'since', i.since) ORDER BY i.since, i.reason)
                      FROM stops i
                     WHERE i.creator = d.streamer_id
                       AND (i.scope = 'creator' OR i.donation_id = p.donation_id)) AS blocks,
                   -- a payout batch leaves the whole account out for it (0097): said, never which donation or why
                   EXISTS (SELECT 1 FROM stops i WHERE i.creator = d.streamer_id
                            AND i.scope = 'donation' AND i.donation_id IS DISTINCT FROM p.donation_id) AS elsewhere,
                   -- withheld is the rule's answer, and no answer is withheld too; its parts only name the cause
                   CASE WHEN (SELECT r.o_held FROM rule r WHERE r.o_donation_id = d.id) IS NOT FALSE
                        THEN CASE WHEN (d.moderation_status NOT IN {_HELD.APPROVED}
                                      AND NOT public.ledger_payout_exported(d.id, now()))
                                  OR {_HELD._STILL_HELD.format('d.id')}
                                  THEN 'donation_not_approved' ELSE 'withheld_by_payout_rule' END END AS withheld,
                   CASE WHEN a.reason = 'unknown_accrual'
                        THEN CASE WHEN EXISTS (SELECT 1 FROM public.ledger_entries k WHERE k.donation_id = d.id
                                               AND k.component = 'commission') THEN 'commission_record_missing' END
                        ELSE a.reason END AS agency
            FROM page p JOIN public.donations d ON d.id = p.donation_id
            CROSS JOIN LATERAL (SELECT public.agency_commission_block_reason(d.id) AS reason) a
        ), totals AS (
            SELECT jsonb_object_agg(c.currency, c.t) AS t FROM (
                SELECT l.currency::text AS currency, jsonb_build_object(
                    'lines', count(*), 'gross_minor', sum(l.gross_minor), 'net_minor', sum(l.net_minor),
                    'fee', jsonb_build_object(
                        'total_minor', CASE WHEN bool_and(l.fee_status = 'reported') THEN sum(l.fee_minor) END,
                        'reported', count(*) FILTER (WHERE l.fee_status = 'reported'),
                        'not_reported_by_provider', count(*) FILTER (WHERE l.fee_status = 'not_reported_by_provider'),
                        'unverified_historical', count(*) FILTER (WHERE l.fee_status = 'unverified_historical')),
                    'tax', jsonb_build_object(
                        'total_minor', CASE WHEN bool_and(l.tax_status = 'reported') THEN sum(l.tax_minor) END,
                        'reported', count(*) FILTER (WHERE l.tax_status = 'reported'),
                        'not_reported_by_provider', count(*) FILTER (WHERE l.tax_status = 'not_reported_by_provider'),
                        'unverified_historical', count(*) FILTER (WHERE l.tax_status = 'unverified_historical'))) AS t
                FROM lines l GROUP BY l.currency) c
        )
        SELECT 'ok'::text, jsonb_build_object(
            'mode', 'read_only', 'as_of', now(), 'provider', p_provider, 'settlement_ref', p_ref,
            'limit', p_limit, 'offset', p_offset, 'total', (SELECT count(*) FROM lines),
            'totals_by_currency', COALESCE((SELECT t FROM totals), '{{}}'::jsonb),
            'payout_gate', (SELECT jsonb_build_object('source', 'hyperchat', 'ok', g.ok, 'reasons', to_jsonb(g.reasons),
                                                      'as_of', g.as_of)
                              FROM public.payment_payout_gate() g WHERE g.provider = p_provider),
            'lines', COALESCE((SELECT jsonb_agg(jsonb_build_object(
                'line_ref', p.line_ref, 'kind', p.kind, 'provider_payment_id', p.provider_payment_id,
                'currency', p.currency, 'occurred_at', p.occurred_at,
                'gross_minor', p.gross_minor, 'net_minor', p.net_minor,
                'fee', jsonb_build_object('status', p.fee_status,
                                          'minor', CASE WHEN p.fee_status = 'reported' THEN p.fee_minor END,
                                          'unverified_stored_minor',
                                          CASE WHEN p.fee_status = 'unverified_historical' THEN p.fee_minor END),
                'tax', jsonb_build_object('status', p.tax_status,
                                          'minor', CASE WHEN p.tax_status = 'reported' THEN p.tax_minor END,
                                          'unverified_stored_minor',
                                          CASE WHEN p.tax_status = 'unverified_historical' THEN p.tax_minor END),
                'provider_hold', jsonb_build_object(
                    'source', 'provider',
                    'status', CASE WHEN p.on_hold THEN 'on_hold' WHEN NOT p.on_hold THEN 'not_on_hold'
                                   ELSE 'not_reported_by_provider' END,
                    'reason', NULL, 'reason_status', 'not_reported_by_provider',
                    'observed_at', p.hold_observed_at, 'provider_status', p.provider_status,
                    'available_on', p.available_on),
                'hyperchat_hold', CASE WHEN p.donation_id IS NULL THEN jsonb_build_object(
                        'source', 'hyperchat', 'status', 'no_linked_donation', 'reasons', NULL)
                    ELSE jsonb_build_object(
                        'source', 'hyperchat', 'donation_id', p.donation_id,
                        'status', CASE WHEN COALESCE(h.withheld, h.agency) IS NOT NULL OR h.blocks IS NOT NULL OR h.elsewhere
                                       THEN 'held' ELSE 'not_held' END,
                        'reasons', COALESCE(h.blocks, '[]'::jsonb)
                                   || CASE WHEN h.elsewhere THEN jsonb_build_array(jsonb_build_object(
                                                'source', 'hyperchat', 'scope', 'creator',
                                                'reason', 'stopped_by_another_donation', 'since', NULL))
                                           ELSE '[]'::jsonb END
                                   || CASE WHEN h.withheld IS NULL THEN '[]'::jsonb
                                           ELSE jsonb_build_array(jsonb_build_object(
                                                'source', 'hyperchat', 'scope', 'donation',
                                                'reason', h.withheld, 'since', NULL)) END
                                   || CASE WHEN h.agency IS NULL THEN '[]'::jsonb
                                           ELSE jsonb_build_array(jsonb_build_object(
                                                'source', 'hyperchat', 'scope', 'agency_commission',
                                                'reason', h.agency, 'since', NULL)) END) END)
                ORDER BY p.id) FROM page p LEFT JOIN held h ON h.id = p.id), '[]'::jsonb));
    END $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        g text;
        f text;
        bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{ROLES_SQL}] LOOP
            FOREACH f IN ARRAY ARRAY['{READER}', '{LIST}'] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app') THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
            IF has_function_privilege(g, '{_SYNC.APPLY}', 'EXECUTE') <> (g = 'hyperchat_settle') THEN
                bad := bad || format('%s EXECUTE %s', g, '{_SYNC.APPLY}');
            END IF;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0155 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def _list_grants() -> None:
    op.execute(f"REVOKE ALL ON FUNCTION {LIST} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {LIST} TO hyperchat_app")


def upgrade() -> None:
    op.execute(COLUMNS_SQL)
    op.execute(ROW_OK)
    op.execute(IMPORT)
    op.execute(APPLY)
    op.execute(f"DROP FUNCTION {LIST}")
    op.execute(LIST_SQL)
    _list_grants()
    op.execute(READER_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {READER} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {READER} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {READER}")
    op.execute(f"DROP FUNCTION {LIST}")
    op.execute(OLD_LIST)
    _list_grants()
    op.execute(OLD_APPLY)
    op.execute(OLD_IMPORT)
    op.execute(OLD_ROW_OK)
    op.execute(COLUMNS_DOWN_SQL)
