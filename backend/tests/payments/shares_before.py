"""TEST-ONLY. Migration 0125 reads a creator's donations once for the batch check, with and without the batch's own payout. Here is
the function as it was with a call for each of the two, to the letter."""

import hashlib
from contextlib import contextmanager

from tests.integration import fixture_db

BEFORE = "public.test_shares_before"
MD5 = "927b4a173772d7da5fa8c44cd7188af5"  # as the verifier had it
TEXT = """
    CREATE FUNCTION public.test_shares_before(p_streamer uuid, p_as_of timestamptz, p_without bigint, p_amount bigint)
    RETURNS TABLE (o_item_kind text, o_item_id text, o_worth bigint, o_counted bigint, o_settled bigint, o_change bigint,
                   o_held bigint, o_creator_rate bigint, o_provider_rate bigint, o_not_back bigint, o_due boolean,
                   o_withheld boolean, o_retained bigint, o_fee_bp integer, o_free bigint, o_by_rates bigint,
                   o_by_amount bigint, o_left bigint)
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        WITH p AS (
            SELECT i.id, i.reserve_left_inr_paise, i.calculated_at, EXISTS (
                SELECT 1 FROM public.ledger_payout_batch_lines xl
                JOIN public.ledger_payout_batch_events xe ON xe.batch_id = xl.batch_id AND xe.event = 'exported'
                WHERE xl.instruction_id = i.id AND xl.excluded_reason IS NULL) AS exported
            FROM public.ledger_payout_instructions i
            WHERE i.streamer_id = p_streamer AND i.outcome = 'instructed' AND i.as_of < p_as_of
              AND (EXISTS (
                SELECT 1 FROM public.ledger_payout_batch_lines xl
                JOIN public.ledger_payout_batch_events xe ON xe.batch_id = xl.batch_id AND xe.event = 'exported'
                WHERE xl.instruction_id = i.id AND xl.excluded_reason IS NULL) OR NOT EXISTS (SELECT 1 FROM public.ledger_payout_instruction_voids xv WHERE xv.instruction_id = i.id))),
        prev AS (SELECT p.* FROM p WHERE p.id IS DISTINCT FROM p_without ORDER BY p.id DESC LIMIT 1),
        m AS (SELECT s.item_kind, s.item_id, s.change_inr_paise AS settled, s.not_back_inr_paise AS not_back, p.id
              FROM public.ledger_payout_instruction_shares s JOIN p ON p.id = s.instruction_id),
        s AS (SELECT m.item_kind, m.item_id, sum(m.settled) AS settled
              FROM m WHERE m.id IS DISTINCT FROM p_without GROUP BY m.item_kind, m.item_id),
        lost AS (SELECT m.item_kind, m.item_id, m.not_back FROM m JOIN prev ON prev.id = m.id),
        lows AS (  -- the settled share after the newest exported payout and after every later one
            SELECT t.item_id, LEAST(min(t.total), CASE WHEN min(t.id) > min(e.id) THEN 0 END) AS lowest
            FROM (SELECT m.item_id, m.id, sum(m.settled) OVER w AS total, lead(m.id) OVER w AS next_id
                  FROM m WHERE m.item_kind = 'donation' WINDOW w AS (PARTITION BY m.item_id ORDER BY m.id)) t
            JOIN (SELECT max(p.id) AS id FROM p WHERE p.exported) e ON t.next_id IS NULL OR t.next_id > e.id
            WHERE e.id IS NOT NULL GROUP BY t.item_id),
        step AS (SELECT r.entry_no, r.recorded_at, COALESCE(r.amount_inr_paise, 0) AS amount,  -- released: 0
                        lag(COALESCE(r.amount_inr_paise, 0), 1, 0::bigint) OVER (ORDER BY r.entry_no) AS was
                 FROM public.ledger_creator_reserve_events r WHERE r.streamer_id = p_streamer AND r.kind = 'amount'),
        chosen AS (SELECT COALESCE((SELECT step.amount FROM step ORDER BY step.entry_no DESC LIMIT 1), 0) AS amount,
                          (SELECT max(step.recorded_at) FROM step WHERE step.amount > step.was) AS cut),  -- raised last
        fixed AS (SELECT COALESCE(p_amount, chosen.amount) AS amount,
                         CASE WHEN p_amount > chosen.amount THEN 'infinity'::timestamptz ELSE chosen.cut END AS cut
                  FROM chosen),
        rate AS (SELECT r.entry_no, r.recorded_at, COALESCE(r.rate_bp, 0) AS rate_bp  -- released: 0
                 FROM public.ledger_creator_reserve_events r WHERE r.streamer_id = p_streamer AND r.kind = 'rate'),
        d AS (SELECT b.*, x.moderation_status IN ('approved', 'auto_approved') AS approved,
                     CASE WHEN p_amount IS NOT NULL OR EXISTS (SELECT 1 FROM public.ledger_creator_reserve_events r WHERE r.streamer_id = p_streamer)
                          THEN public.ledger_donation_arrived(b.o_donation_id) END AS arrived
              FROM public.ledger_payout_donations(p_streamer, p_as_of) b
              JOIN public.donations x ON x.id = b.o_donation_id),
        i AS (
            SELECT 'donation'::text AS item_kind, d.o_donation_id::text AS item_id, d.o_creator AS worth,
                   CASE WHEN NOT d.o_due OR d.o_held THEN 0 WHEN d.approved THEN d.o_creator
                        ELSE LEAST(d.o_creator, COALESCE(lows.lowest, 0)) END::bigint AS counted,
                   -- the ledger's own half-away-from-zero rounding, each rate for itself
                   CASE WHEN d.approved AND d.o_reserving THEN public.ledger_rule_tds(d.o_creator, d.o_reserve_bp)
                        ELSE 0 END AS by_provider,
                   CASE WHEN d.approved AND c.rate_bp > 0 THEN public.ledger_rule_tds(d.o_creator, c.rate_bp)
                        ELSE 0 END AS by_creator,
                   d.o_due AS due, NOT d.o_due OR d.o_held AS withheld, d.o_retained AS retained, d.o_fee_bp AS fee_bp,
                   d.arrived, false AS linked, false AS write_off
            FROM d LEFT JOIN lows ON lows.item_id = d.o_donation_id::text
            -- the lowest rate since the donation arrived; it arrived before the first step: none
            CROSS JOIN LATERAL (SELECT COALESCE((SELECT min(rate.rate_bp) FROM rate WHERE rate.entry_no >= (
                         SELECT max(q.entry_no) FROM rate q WHERE q.recorded_at < d.arrived)), 0) AS rate_bp) c
            UNION ALL
            SELECT 'adjustment', j.id::text, j.amount_inr_paise, j.amount_inr_paise, 0, 0, true, false, 0, NULL,
                   j.recorded_at, j.undoes_id IS NOT NULL, j.kind = 'write_off'
            FROM public.ledger_adjustments j WHERE j.streamer_id = p_streamer AND j.recorded_at <= p_as_of),
        u AS (SELECT i.*, COALESCE(s.settled, 0)::bigint AS settled,
                     (i.counted - COALESCE(s.settled, 0))::bigint AS unsettled, COALESCE(lost.not_back, 0) AS not_back
              FROM i LEFT JOIN s ON s.item_kind = i.item_kind AND s.item_id = i.item_id
              LEFT JOIN lost ON lost.item_kind = i.item_kind AND lost.item_id = i.item_id),
        r AS (SELECT u.*, LEAST(u.by_provider, GREATEST(u.unsettled, 0)) AS provider_part FROM u),
        v AS (SELECT r.*, LEAST(r.by_creator, GREATEST(r.unsettled, 0) - r.provider_part) AS creator_part FROM r),
        y AS (SELECT v.*, v.unsettled - v.provider_part - v.creator_part AS rest, fixed.amount,
                     COALESCE(v.arrived <= fixed.cut, false) OR v.linked AS whole
              FROM v CROSS JOIN fixed),
        a AS (SELECT y.*, CASE WHEN y.whole THEN GREATEST(y.rest, 0)
                               ELSE LEAST(GREATEST(y.rest, 0), y.not_back) END AS place FROM y),
        t AS (SELECT a.*, sum(a.unsettled) OVER () AS free, sum(a.provider_part + a.creator_part) OVER () AS rates,
                     sum(a.place + LEAST(a.rest, 0)
                         + CASE WHEN a.write_off THEN GREATEST(a.rest, 0) - a.place ELSE 0 END) OVER ()
                         + COALESCE((SELECT LEAST(prev.reserve_left_inr_paise, 0) FROM prev CROSS JOIN fixed
                                     WHERE COALESCE(prev.calculated_at > fixed.cut, true)), 0) AS left_now,
                     -- newest first; at one moment adjustments before donations, then the id
                     COALESCE(sum(a.place) OVER (ORDER BY a.arrived DESC NULLS LAST, a.item_kind, a.item_id COLLATE "C"
                                                 ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) AS newer_places
              FROM a),
        h AS (SELECT t.*, GREATEST(LEAST(t.amount, t.left_now), 0) AS by_amount FROM t),
        o AS (SELECT h.*, LEAST(h.place, GREATEST(h.by_amount - h.newer_places, 0)) AS held FROM h)
        SELECT o.item_kind, o.item_id, o.worth, o.counted, o.settled, (o.rest - o.held)::bigint, o.held::bigint,
               o.creator_part::bigint, o.provider_part::bigint,
               -- lost after a payout and not back yet; what the fixed amount holds of it stays in it
               CASE WHEN o.item_kind = 'donation' THEN GREATEST(o.not_back + GREATEST(-o.rest, 0) - CASE WHEN o.whole THEN 0
                         ELSE LEAST(o.not_back, GREATEST(o.rest, 0)) - o.held END, 0) ELSE 0 END::bigint,
               o.due, o.withheld, o.retained, o.fee_bp, o.free::bigint,
               LEAST(o.rates, GREATEST(o.free, 0))::bigint, o.by_amount::bigint, o.left_now::bigint
        FROM o
    $$
"""


@contextmanager
def installed():
    """The old function beside the installed one, under a name of its own."""
    assert hashlib.md5(TEXT.split("$$")[1].encode()).hexdigest() == MD5
    try:
        with fixture_db() as conn:
            conn.execute(TEXT)
        yield
    finally:
        with fixture_db() as conn:
            conn.execute(f"DROP FUNCTION IF EXISTS {BEFORE}(uuid, timestamptz, bigint, bigint)")
