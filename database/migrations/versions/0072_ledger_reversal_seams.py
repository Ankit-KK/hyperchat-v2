"""Shared ledger L2: refund and dispute reversals (Razorpay, shadow), the commission reversal seam and the refusing
seams of the open decisions (coordinator 2026-12-04).

Revision ID: 0072
Revises: 0071

0072 follows 0071 (Stripe reversals stage A, #254) on main 823a48c.

What 0067 already does, unchanged here: ledger_post_donation mirrors PAY-15's cumulative reversal (refunds, a lost
dispute applied by the accounting core, a won dispute or payment_accounting_revert bringing it down again) as
component_reversal rows, one set per donation_credit_events row (source_version = its id, UNIQUE per donation, kind,
component and source: exactly once). Each component's cumulative reversal is its original share minus the OD-L1 rule
on what remains, so it lies between 0 and the original share; a held donation posts nothing new until PAY-15
resolves or reverts it. No shortfall can arise (nothing is paid out), so nothing is carried forward.

New here, functions only (no table, no column, no grant to any role, nothing of PAY-15 or 0067 replaced):

* ledger_reversal_state(donation)
                        the seam a later agency-commission posting calls (Partner, #252): it takes the ledger poster's
                        own advisory lock for the donation (so a commission row and the poster's rows never interleave)
                        and returns the ledger's mirrored state: the newest source_version, gross and its cumulative
                        reversal, platform and its cumulative reversal, in the payment currency's minor units and in INR
                        paise. No row when the donation is not recognized. Only the donation-share components
                        (gross, platform, creator, tds) are read: commission rows never move any output. The
                        commission reversal keys on the same source_version, so it follows exactly the reversals the
                        ledger posted. Owner-only: the caller
                        is the owner's posting definer. It reads only ledger_entries (never a PAY-15 table).
* ledger_holdback_apply(donation, amount)            OD-L2 (holdback) is open: refuses, writes nothing.
* ledger_carry_forward(streamer, shortfall)          OD-L3 (carry-forward limit) is open: refuses, writes nothing.
* ledger_adjustment_post(streamer, amount, reason)   L-ADJ-1 (adjustments) is open: refuses, writes nothing.
* ledger_settlement_record(donation, settlement ref) settlement records wait for G2 (V2 stores no settlement data;
                                                     GP v1.2 07 §3): refuses, writes nothing.
                        The four refusing seams refuse with SQLSTATE feature_not_supported (0A000) whatever the input, the owner too;
                        owner-only.

A self-check refuses unless no role but the owner may execute any of the five. Downgrade drops them (no data).
"""

from alembic import op

revision = "0072"
down_revision = "0071"
branch_labels = None
depends_on = None

EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_stepup, "
            "hyperchat_readonly, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, "
            "hyperchat_rates, hyperchat_ledger, PUBLIC")
STATE = "public.ledger_reversal_state(uuid)"
HOLDBACK = "public.ledger_holdback_apply(uuid, bigint)"
CARRY = "public.ledger_carry_forward(uuid, bigint)"
ADJUST = "public.ledger_adjustment_post(uuid, bigint, text)"
SETTLE = "public.ledger_settlement_record(uuid, text)"
FUNCTIONS = (STATE, HOLDBACK, CARRY, ADJUST, SETTLE)
LOCK_SPACE = 1818582885  # 0067's poster key space (ASCII 'ledg'): the seam serialises with the poster

STATE_SQL = f"""
    CREATE FUNCTION public.ledger_reversal_state(p_donation uuid)
    RETURNS TABLE (o_source_version bigint, o_gross_minor bigint, o_gross_inr_paise bigint, o_reversed_minor bigint,
                   o_reversed_inr_paise bigint, o_platform_minor bigint, o_platform_inr_paise bigint,
                   o_platform_reversed_minor bigint, o_platform_reversed_inr_paise bigint)
    LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF p_donation IS NULL THEN
            RAISE EXCEPTION 'a donation is required' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        -- the poster's own lock: a commission posting in this transaction never interleaves with ledger_post_donation
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, hashtext(p_donation::text));
        RETURN QUERY
            SELECT max(l.source_version),
                   COALESCE(sum(l.amount_minor) FILTER (WHERE l.entry_kind = 'gross_recognized'), 0)::bigint,
                   COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind = 'gross_recognized'), 0)::bigint,
                   COALESCE(sum(l.amount_minor) FILTER (WHERE l.entry_kind = 'component_reversal'
                                                        AND l.component = 'gross'), 0)::bigint,
                   COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind = 'component_reversal'
                                                            AND l.component = 'gross'), 0)::bigint,
                   COALESCE(sum(l.amount_minor) FILTER (WHERE l.entry_kind = 'platform_allocation'), 0)::bigint,
                   COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind = 'platform_allocation'), 0)::bigint,
                   COALESCE(sum(l.amount_minor) FILTER (WHERE l.entry_kind = 'component_reversal'
                                                        AND l.component = 'platform'), 0)::bigint,
                   COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind = 'component_reversal'
                                                            AND l.component = 'platform'), 0)::bigint
            FROM public.ledger_entries l
            -- the donation's own shares only: a commission row (any kind, any source_version) never moves an output
            WHERE l.donation_id = p_donation AND l.component IN ('gross', 'platform', 'creator', 'tds')
            HAVING count(*) FILTER (WHERE l.entry_kind = 'gross_recognized') = 1;
    END $$
"""


def _refusing(name: str, args: str, decision: str, what: str) -> str:
    return f"""
        CREATE FUNCTION public.{name}({args}) RETURNS void
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            RAISE EXCEPTION '{what} is not built: {decision} is an open owner decision (nothing was written)'
                USING ERRCODE = 'feature_not_supported';
        END $$
    """


SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        g text;
        f text;
        bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY['hyperchat_app', 'hyperchat_worker', 'hyperchat_auth', 'hyperchat_lifecycle',
                                 'hyperchat_stepup', 'hyperchat_readonly', 'hyperchat_payrecovery',
                                 'hyperchat_paymonitor', 'hyperchat_alertdelivery', 'hyperchat_rates', 'hyperchat_ledger',
                                 'public'] LOOP
            FOREACH f IN ARRAY ARRAY['{STATE}', '{HOLDBACK}', '{CARRY}', '{ADJUST}', '{SETTLE}'] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION 'ledger reversal seams migration stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(STATE_SQL)
    op.execute(_refusing("ledger_holdback_apply", "p_donation uuid, p_amount_minor bigint", "OD-L2", "a holdback"))
    op.execute(_refusing("ledger_carry_forward", "p_streamer uuid, p_shortfall_minor bigint", "OD-L3",
                         "a shortfall carry-forward"))
    op.execute(_refusing("ledger_adjustment_post", "p_streamer uuid, p_amount_minor bigint, p_reason text", "L-ADJ-1",
                         "a ledger adjustment"))
    op.execute(_refusing("ledger_settlement_record", "p_donation uuid, p_settlement_ref text", "G2",
                         "a settlement record"))
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(FUNCTIONS)} FROM {EVERYONE}")  # owner-only
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {', '.join(FUNCTIONS)}")
