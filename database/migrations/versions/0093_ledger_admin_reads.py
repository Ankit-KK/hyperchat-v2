"""Admin reads over the shadow ledger (read only; Partner/Ledger item "admin ledger view").

Revision ID: 0093
Revises: 0092

The admin ledger view needs the API (running as hyperchat_app) to read the ledger. 0067 and 0083 keep the ledger tables
closed to every runtime role but hyperchat_readonly (CR-02: gross only on creator surfaces), and no ledger reader is
granted to hyperchat_app. This adds exactly three read-only SECURITY DEFINER functions and grants nothing on any table:
hyperchat_app still has no SELECT on ledger_entries, ledger_fx_provisional or ledger_adjustments.

* ledger_admin_summary(actor, streamer)
      a creator's shadow ledger balance BEFORE payout blocks and exclusions (0075's ledger_payout_figures, as of now),
      the totals of their ledger entries per kind and component in INR paise, and what would still stop a payout of
      that balance (R2):
        payout_blocks    0084's payout_blocks_in_force(creator, now), the predicate the payout build calls, counted per
                         scope and reason (no donation id, no provider reference);
        excluded_reason  what 0090's batch close would record for the creator's line: account_missing,
                         account_unverified, fx_unreconciled or null. The CASE is taken from 0090's CLOSE_SQL text at
                         migration time and run unchanged (never a re-typed copy), over the same
                         ledger_payout_account_fingerprint lateral.
* ledger_admin_entries(actor, streamer, kind, from, to, limit, offset)
      the ledger entries, newest first, filtered by creator (optional), kind and posting date; limit 1..200 and offset
      0..100000 are enforced HERE, not only in the route. No payment id is returned.
* ledger_admin_fx(actor, streamer, limit)
      0083's provisional FX records (Stripe, non-INR), each marked settled or unsettled (L-FX-1), newest unsettled
      first, with the unsettled count and INR total over the whole filter.
      N1: "settled" means a ledger entry of kind fx_settlement_adjustment exists for the donation. Nothing writes that
      kind yet (gap A1), so every record reads unsettled today; A1 must keep that kind as the settled marker or change
      this reader (and the summary's unsettled_fx) in the same change.

Every function: the actor is the authenticated administrator's id, passed by the route and never a client value
(SEC-09); it must be an active admin (users.role = 'admin' and is_active), else o_result = 'not_authorized' and nothing
is read. STABLE, SECURITY DEFINER, search_path = pg_catalog, pg_temp, every reference schema-qualified, EXECUTE revoked
from PUBLIC and every runtime role and granted to hyperchat_app only. Nothing is written, no table is created or granted,
no existing object is replaced. Results: ok, not_authorized, bad_request, not_found (the creator).

The role list is 0088's RUNTIME (every LOGIN runtime role, 0087's hyperchat_ledger_poster included) plus PUBLIC; not
0091/0092's RUNTIME, which is a two-role pair for their DML revokes. The REVOKE names every one of them, and the
self-check pins EXECUTE on the three functions for each (hyperchat_app only) and that hyperchat_app holds no SELECT on
the three ledger tables.
"""

import importlib.util
import pathlib
import re

from alembic import op

revision = "0093"
down_revision = "0092"
branch_labels = None
depends_on = None


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_LEDGER_83 = _load("0083_ledger_stripe_postings.py")
RUNTIME = tuple(_load("0088_stripe_monitor_recovery_reconciler.py").RUNTIME)  # every LOGIN runtime role (0087's poster)
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))
FX_KIND = _LEDGER_83.FX_KIND
assert "hyperchat_ledger_poster" in RUNTIME and "hyperchat_app" in RUNTIME

# R2: 0090's batch-close exclusion, verbatim. It reads p.streamer_id, p_as_of and the lateral f (the creator's
# ledger_payout_account_fingerprint); the summary provides exactly those names, so the text runs unchanged.
_EXCLUSION = re.search(r"CASE WHEN f\.o_account IS NULL.*? END(?= AS excluded_reason)",
                       _load("0090_ledger_payout_batches.py").CLOSE_SQL, re.S)
assert _EXCLUSION, "0090's exclusion CASE not found"
EXCLUSION = _EXCLUSION.group(0)
assert all(r in EXCLUSION for r in ("'account_missing'", "'account_unverified'", "'fx_unreconciled'"))

SUMMARY = "public.ledger_admin_summary(uuid, uuid)"
ENTRIES = (
    "public.ledger_admin_entries(uuid, uuid, text, timestamp with time zone, timestamp with time zone, integer, integer)"
)
FX = "public.ledger_admin_fx(uuid, uuid, integer)"
KINDS = (
    "gross_recognized",
    "platform_allocation",
    "creator_entitlement",
    "tds_withheld",
    "agency_commission_accrued",
    "component_reversal",
    FX_KIND,
)
KINDS_SQL = ", ".join(f"'{k}'" for k in KINDS)
ROLES_SQL = ", ".join(f"'{r}'" for r in (*RUNTIME, "public"))

ADMIN = "EXISTS (SELECT 1 FROM public.users u WHERE u.id = p_actor AND u.role = 'admin' AND u.is_active)"

SUMMARY_SQL = f"""
    CREATE FUNCTION public.ledger_admin_summary(p_actor uuid, p_streamer uuid)
    RETURNS TABLE (o_result text, o_data jsonb)
    LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        p_as_of timestamptz := now();  -- named as in 0090's close, so its exclusion CASE runs unchanged
        v_figures record;
        v_totals jsonb;
        v_blocks jsonb;
        v_excluded text;
    BEGIN
        IF NOT {ADMIN} THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::jsonb; RETURN;
        END IF;
        IF p_streamer IS NULL THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::jsonb; RETURN;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM public.streamers s WHERE s.id = p_streamer) THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::jsonb; RETURN;
        END IF;
        SELECT * INTO v_figures FROM public.ledger_payout_figures(p_streamer, p_as_of);
        SELECT COALESCE(jsonb_agg(jsonb_build_object('entry_kind', t.entry_kind, 'component', t.component,
                                                     'entries', t.n, 'amount_inr_paise', t.total)
                                  ORDER BY t.entry_kind, t.component), '[]'::jsonb)
          INTO v_totals
          FROM (SELECT l.entry_kind, l.component, count(*) AS n, COALESCE(sum(l.amount_inr_paise), 0)::bigint AS total
                  FROM public.ledger_entries l WHERE l.streamer_id = p_streamer
                 GROUP BY l.entry_kind, l.component) t;
        SELECT COALESCE(jsonb_agg(jsonb_build_object('scope', b.scope, 'reason', b.reason, 'count', b.n)
                                  ORDER BY b.scope, b.reason), '[]'::jsonb)
          INTO v_blocks
          FROM (SELECT i.scope, i.reason, count(*) AS n FROM public.payout_blocks_in_force(p_streamer, p_as_of) i
                 GROUP BY i.scope, i.reason) b;
        SELECT {EXCLUSION}
          INTO v_excluded
          FROM (SELECT p_streamer AS streamer_id) p
          LEFT JOIN LATERAL public.ledger_payout_account_fingerprint(p.streamer_id) f ON true;
        RETURN QUERY SELECT 'ok'::text, jsonb_build_object(
            'mode', 'shadow', 'streamer_id', p_streamer, 'as_of', p_as_of,
            'basis', 'ledger balance before payout blocks and exclusions',
            'payout_blocks', v_blocks, 'excluded_reason', v_excluded,
            'eligible_net_inr_paise', v_figures.o_eligible_net, 'reserved_inr_paise', v_figures.o_reserved,
            'adjustments_inr_paise', v_figures.o_adjustments, 'instructed_before_inr_paise', v_figures.o_instructed_before,
            'balance_inr_paise', v_figures.o_balance, 'retained_platform_inr_paise', v_figures.o_retained_platform,
            'waived_inr_paise', v_figures.o_waived, 'held_inr_paise', v_figures.o_held,
            'totals', v_totals,
            'unsettled_fx', (SELECT count(*) FROM public.ledger_fx_provisional f
                              WHERE f.streamer_id = p_streamer AND NOT EXISTS (
                                  SELECT 1 FROM public.ledger_entries l WHERE l.donation_id = f.donation_id
                                     AND l.entry_kind = '{FX_KIND}')));
    END $$
"""

ENTRIES_SQL = f"""
    CREATE FUNCTION public.ledger_admin_entries(p_actor uuid, p_streamer uuid, p_kind text, p_from timestamptz,
                                                p_to timestamptz, p_limit integer, p_offset integer)
    RETURNS TABLE (o_result text, o_data jsonb)
    LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF NOT {ADMIN} THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::jsonb; RETURN;
        END IF;
        IF p_limit IS NULL OR p_limit < 1 OR p_limit > 200 OR p_offset IS NULL OR p_offset < 0 OR p_offset > 100000
           OR (p_kind IS NOT NULL AND p_kind NOT IN ({KINDS_SQL}))
           OR (p_from IS NOT NULL AND p_to IS NOT NULL AND p_from > p_to) THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::jsonb; RETURN;
        END IF;
        RETURN QUERY SELECT 'ok'::text, jsonb_build_object(
            'mode', 'shadow', 'limit', p_limit, 'offset', p_offset,
            'entries', COALESCE((
                SELECT jsonb_agg(to_jsonb(x) ORDER BY x.posted_at DESC, x.id DESC)
                  FROM (SELECT l.id, l.donation_id, l.streamer_id, l.entry_kind, l.component, l.currency::text AS currency,
                               l.amount_minor, l.amount_inr_paise, l.provider, l.source_version, l.fee_bp, l.tds_bp,
                               l.rate_bp, l.posted_at
                          FROM public.ledger_entries l
                         WHERE (p_streamer IS NULL OR l.streamer_id = p_streamer)
                           AND (p_kind IS NULL OR l.entry_kind = p_kind)
                           AND (p_from IS NULL OR l.posted_at >= p_from)
                           AND (p_to IS NULL OR l.posted_at <= p_to)
                         ORDER BY l.posted_at DESC, l.id DESC LIMIT p_limit OFFSET p_offset) x), '[]'::jsonb));
    END $$
"""

FX_SQL = f"""
    CREATE FUNCTION public.ledger_admin_fx(p_actor uuid, p_streamer uuid, p_limit integer)
    RETURNS TABLE (o_result text, o_data jsonb)
    LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        v_count bigint;
        v_inr bigint;
    BEGIN
        IF NOT {ADMIN} THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::jsonb; RETURN;
        END IF;
        IF p_limit IS NULL OR p_limit < 1 OR p_limit > 200 THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::jsonb; RETURN;
        END IF;
        SELECT count(*), COALESCE(sum(f.amount_inr_paise), 0)::bigint INTO v_count, v_inr
          FROM public.ledger_fx_provisional f
         WHERE (p_streamer IS NULL OR f.streamer_id = p_streamer)
           AND NOT EXISTS (SELECT 1 FROM public.ledger_entries l WHERE l.donation_id = f.donation_id
                              AND l.entry_kind = '{FX_KIND}');
        RETURN QUERY SELECT 'ok'::text, jsonb_build_object(
            'mode', 'shadow', 'limit', p_limit, 'unsettled_count', v_count, 'unsettled_inr_paise', v_inr,
            'records', COALESCE((
                SELECT jsonb_agg(to_jsonb(x) ORDER BY x.settled, x.recorded_at DESC, x.donation_id)
                  FROM (SELECT f.donation_id, f.streamer_id, f.currency::text AS currency, f.amount_minor,
                               f.amount_inr_paise, f.exchange_rate_inr, f.rate_date, f.rate_source, f.recorded_at,
                               EXISTS (SELECT 1 FROM public.ledger_entries l WHERE l.donation_id = f.donation_id
                                          AND l.entry_kind = '{FX_KIND}') AS settled
                          FROM public.ledger_fx_provisional f
                         WHERE (p_streamer IS NULL OR f.streamer_id = p_streamer)
                         ORDER BY settled, f.recorded_at DESC, f.donation_id LIMIT p_limit) x), '[]'::jsonb));
    END $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        g text;
        f text;
        t text;
        bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{ROLES_SQL}] LOOP
            FOREACH f IN ARRAY ARRAY['{SUMMARY}', '{ENTRIES}', '{FX}'] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app') THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        FOREACH t IN ARRAY ARRAY['public.ledger_entries', 'public.ledger_fx_provisional', 'public.ledger_adjustments'] LOOP
            IF has_table_privilege('hyperchat_app', t, 'SELECT') THEN
                bad := bad || format('hyperchat_app SELECT on %s', t);
            END IF;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0093 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    for sql in (SUMMARY_SQL, ENTRIES_SQL, FX_SQL):
        op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {SUMMARY}, {ENTRIES}, {FX} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {SUMMARY}, {ENTRIES}, {FX} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {FX}, {ENTRIES}, {SUMMARY}")
