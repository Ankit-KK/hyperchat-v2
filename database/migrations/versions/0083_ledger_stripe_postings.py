"""Shared ledger W7: Stripe shadow postings (NEW-L1, owner approval 2026-12-05, register Section 0.2).

Revision ID: 0083  (granted by the coordinator, MIGRATION-QUEUE 2026-12-06)
Revises: 0082 (main's head; re-pointed to the newest merged migration at each rebase)

NEW-L1: append-only Stripe SHADOW postings with the provisional ECB conversion; settlement FX recorded later as
SEPARATE adjustment entries (W9). Nothing here pays, settles or cuts over (P-8): the 0072 seams keep refusing, the
0075 Stripe payout rule stays "not payable". 0083 adds no guard on ledger_payout_rules: only the owner can add a
payout rule (0075), and the payout path must block on ledger_fx_unsettled (below).

* ledger_post_stripe_donation(donation)
                        SECURITY DEFINER, EXECUTE hyperchat_ledger only. A sibling of 0067's ledger_post_donation (which
                        is NOT replaced): its body is 0067's, with the scope swapped and the FX record added, so the
                        OD-L1 rule, the snapshotted rates, the cumulative reversal math (PAY-15's donation_credit_events,
                        which 0071 feeds for Stripe refunds), the PAY-15 hold freeze, the advisory lock and the
                        exactly-once keys are 0067's own. Scope: a paid V2 Stripe attempt of a W1 donation intent
                        (payment_provider 'stripe', payment_account 'stripe', intent_id set: 0076's one-paid-attempt
                        index makes that one posting per intent), order and payment ids set, not imported. Anything else
                        is 'out_of_scope'. A non-INR recognition first proves its provisional conversion against 0065's
                        rate store: exchange_rate_id names an exchange_rates row whose rate for the currency equals the
                        donation's exchange_rate_inr, and amount_inr = round(amount x rate, 2); otherwise
                        'refused_fx_unverified' and nothing is written. An INR Stripe donation (OD-F1 makes Stripe
                        currencies configurable) needs amount_inr = amount and gets no FX record.
* ledger_post_stripe_pending(max)
                        SECURITY DEFINER, EXECUTE hyperchat_ledger only: 0067's batch walker over the Stripe scope.
* ledger_fx_provisional (new, append-only for every role through 0067's ledger_entries_append_only; readonly SELECT):
                        one row per non-INR Stripe recognition, written in the same transaction as its four allocation
                        rows: the provisional INR (amount_inr, the checkout-time ECB conversion), the rate row (FK),
                        the rate, its publication date and source, and the gross_recognized entry it explains.
* ledger_entries        CHECKs widened, no row touched: provider razorpay or stripe, each with its own account
                        ('primary' / 'stripe'); a new kind fx_settlement_adjustment that NOTHING writes until W9:
                        component 'fx', INR only = a signed, non-zero amount_inr_paise (the settled INR minus the
                        provisional INR; amount_minor, the payment-currency column, is 0 because the foreign amount
                        never changes), source_version > 0 = the settlement record's id.
                        0067, 0072, 0073 and 0075 read gross / platform / creator / tds / commission only, so an 'fx'
                        row never moves a figure they compute.
* ledger_fx_unsettled(streamer, as_of)
                        owner-only (EXECUTE nobody): the creator's provisional FX records with no settlement adjustment
                        by as_of. L-FX-1: until settlement FX explains them, they block the affected payouts; the payout
                        path (ledger_payout_figures, 0075, held by the payout session) must block on this function.
                        0075's objects are not touched here; its Stripe seed rule stays non-payable.

Agency commission needs nothing here: 0073's agency_commission_post accrues on any recognized donation, so Stripe
donations follow L-AGENCY-1 unchanged (none for a 0 % creator; min(agency rate, snapshotted fee); capped at the
platform allocation).

A self-check refuses unless the grants are exactly these.
Downgrade refuses while any Stripe entry, FX adjustment entry or FX record exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0083"
down_revision = "0082"
branch_labels = None
depends_on = None


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0083", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old[:80]
    return text.replace(old, new, 1)


_LEDGER = _load("0067_ledger_foundation.py")
CURRENCIES = _load("0065_exchange_rates_writer.py").CURRENCIES  # the columns of exchange_rates (INR per unit)
# every runtime role at the base head (0077's invoice scanner included; 0067's list predates it), and PUBLIC
EVERYONE = _load("0082_identity_matching.py").EVERYONE
POST = "public.ledger_post_stripe_donation(uuid)"
PENDING = "public.ledger_post_stripe_pending(integer)"
UNSETTLED = "public.ledger_fx_unsettled(uuid, timestamp with time zone)"
FX_KIND = "fx_settlement_adjustment"
FX_RESULT = "refused_fx_unverified"

# ── the poster: 0067's body, scope swapped, the FX proof and record added ──
_RATE_CASE = ("CASE d.currency " + " ".join(f"WHEN '{c.upper()}' THEN er.{c}" for c in CURRENCIES) + " END")
POST_SQL = _once(_LEDGER.POST_SQL, "CREATE FUNCTION public.ledger_post_donation(p_donation uuid)",
                 "CREATE FUNCTION public.ledger_post_stripe_donation(p_donation uuid)")
POST_SQL = _once(POST_SQL, "        v_out text := 'unchanged';\n",
                 "        v_out text := 'unchanged';\n        v_fx record;\n")
POST_SQL = _once(POST_SQL, "x.exchange_rate_inr, x.created_at, e.id AS event_id",
                 "x.exchange_rate_inr, x.created_at, x.intent_id, e.id AS event_id")
POST_SQL = _once(POST_SQL, """\
        IF d.payment_provider <> 'razorpay' OR d.payment_account IS DISTINCT FROM 'primary'
           OR d.provider_order_id IS NULL OR COALESCE(d.provider_payment_id, '') = '' THEN
            RETURN 'out_of_scope';  -- Razorpay-only shadow; ambiguous provenance is never posted
        END IF;
""", """\
        IF d.payment_provider <> 'stripe' OR d.payment_account IS DISTINCT FROM 'stripe' OR d.intent_id IS NULL
           OR d.provider_order_id IS NULL OR COALESCE(d.provider_payment_id, '') = '' THEN
            RETURN 'out_of_scope';  -- 0083: a paid Stripe attempt of a W1 donation intent only
        END IF;
""")
POST_SQL = _once(POST_SQL, """\
        IF NOT FOUND THEN
            -- the rate in force at checkout""", f"""\
        IF NOT FOUND THEN
            -- 0083 (NEW-L1): the provisional conversion is proved against 0065's rate store before anything is posted
            IF d.currency = 'INR' THEN
                IF d.amount_inr IS DISTINCT FROM d.amount THEN
                    RETURN '{FX_RESULT}';
                END IF;
            ELSE
                SELECT er.id, er.rate_date, er.source, {_RATE_CASE} AS rate INTO v_fx
                    FROM public.exchange_rates er WHERE er.id = d.exchange_rate_id;
                IF NOT FOUND OR v_fx.rate IS NULL OR v_fx.rate IS DISTINCT FROM d.exchange_rate_inr
                   OR d.amount_inr IS DISTINCT FROM round(d.amount * d.exchange_rate_inr, 2) THEN
                    RETURN '{FX_RESULT}';
                END IF;
            END IF;
            -- the rate in force at checkout""")
POST_SQL = _once(POST_SQL, "            v_out := 'recognized';\n", """\
            v_out := 'recognized';
            IF d.currency <> 'INR' THEN  -- NEW-L1: the provisional ECB conversion, explained once (W9 settles it)
                INSERT INTO public.ledger_fx_provisional (donation_id, streamer_id, currency, amount_minor,
                        amount_inr_paise, exchange_rate_id, exchange_rate_inr, rate_date, rate_source, ledger_entry_id)
                    SELECT d.id, d.streamer_id, d.currency, v_g, v_gi, d.exchange_rate_id, d.exchange_rate_inr,
                           v_fx.rate_date, v_fx.source, l.id
                    FROM public.ledger_entries l WHERE l.donation_id = d.id AND l.entry_kind = 'gross_recognized';
            END IF;
""")

PENDING_SQL = _once(_LEDGER.PENDING_SQL, "CREATE FUNCTION public.ledger_post_pending(p_max integer)",
                    "CREATE FUNCTION public.ledger_post_stripe_pending(p_max integer)")
PENDING_SQL = _once(PENDING_SQL, """\
            WHERE x.payment_status = 'success' AND x.legacy_source_table IS NULL AND x.payment_provider = 'razorpay'
              AND x.payment_account = 'primary' AND""", """\
            WHERE x.payment_status = 'success' AND x.legacy_source_table IS NULL AND x.payment_provider = 'stripe'
              AND x.payment_account = 'stripe' AND x.intent_id IS NOT NULL AND""")
PENDING_SQL = _once(PENDING_SQL, "v_out := public.ledger_post_donation(r.id);",
                    "v_out := public.ledger_post_stripe_donation(r.id);")

FX_TABLE_SQL = """
    CREATE TABLE public.ledger_fx_provisional (
        donation_id uuid PRIMARY KEY,  -- no FK, as ledger_entries: the L4 / L7 checks prove the donation
        streamer_id uuid NOT NULL,
        currency character(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$' AND currency <> 'INR'),
        amount_minor bigint NOT NULL CHECK (amount_minor > 0),
        amount_inr_paise bigint NOT NULL CHECK (amount_inr_paise >= 0),  -- provisional: checkout-time ECB conversion
        exchange_rate_id bigint NOT NULL REFERENCES public.exchange_rates(id) ON DELETE RESTRICT,
        exchange_rate_inr numeric(14,6) NOT NULL CHECK (exchange_rate_inr > 0),
        rate_date date NOT NULL,
        rate_source text NOT NULL CHECK (rate_source IN ('frankfurter_ecb', 'owner_override')),
        ledger_entry_id bigint NOT NULL UNIQUE,  -- the gross_recognized row it explains (no FK: append-only table)
        recorded_at timestamptz NOT NULL DEFAULT now(),
        recorded_by text NOT NULL DEFAULT session_user
    )
"""

# ledger_entries: (constraint, 0067's definition, 0083's definition)
CHECKS = (
    ("ledger_entries_provider_check", "provider = 'razorpay'", "provider IN ('razorpay', 'stripe')"),
    ("ledger_entries_account_check", "account = 'primary'",
     "(provider = 'razorpay' AND account = 'primary') OR (provider = 'stripe' AND account = 'stripe')"),
    ("ledger_entries_entry_kind_check",
     "entry_kind IN ('gross_recognized', 'platform_allocation', 'creator_entitlement', 'tds_withheld', "
     "'agency_commission_accrued', 'component_reversal')",
     "entry_kind IN ('gross_recognized', 'platform_allocation', 'creator_entitlement', 'tds_withheld', "
     f"'agency_commission_accrued', 'component_reversal', '{FX_KIND}')"),
    ("ledger_entries_component_check", "component IN ('gross', 'platform', 'creator', 'tds', 'commission')",
     "component IN ('gross', 'platform', 'creator', 'tds', 'commission', 'fx')"),
    ("ledger_entries_kind_component",
     "(entry_kind = 'gross_recognized' AND component = 'gross') OR (entry_kind = 'platform_allocation' AND component = "
     "'platform') OR (entry_kind = 'creator_entitlement' AND component = 'creator') OR (entry_kind = 'tds_withheld' AND "
     "component = 'tds') OR (entry_kind = 'agency_commission_accrued' AND component = 'commission') OR entry_kind = "
     "'component_reversal'",
     "(entry_kind = 'gross_recognized' AND component = 'gross') OR (entry_kind = 'platform_allocation' AND component = "
     "'platform') OR (entry_kind = 'creator_entitlement' AND component = 'creator') OR (entry_kind = 'tds_withheld' AND "
     "component = 'tds') OR (entry_kind = 'agency_commission_accrued' AND component = 'commission') OR (entry_kind = "
     f"'component_reversal' AND component <> 'fx') OR (entry_kind = '{FX_KIND}' AND component = 'fx')"),
    ("ledger_entries_recognition",
     "entry_kind = 'component_reversal' OR (amount_minor >= 0 AND amount_inr_paise >= 0 AND source_version = 0 AND "
     "reversed_target_minor IS NULL)",
     f"entry_kind IN ('component_reversal', '{FX_KIND}') OR (amount_minor >= 0 AND amount_inr_paise >= 0 AND "
     "source_version = 0 AND reversed_target_minor IS NULL)"),
    # W9's settlement FX: a signed, non-zero INR difference (amount_minor is the payment-currency column, which never
    # changes, so 0), keyed by its settlement record's id
    ("ledger_entries_fx_adjustment", None,
     f"entry_kind <> '{FX_KIND}' OR (amount_minor = 0 AND amount_inr_paise <> 0 AND source_version > 0 AND "
     "reversed_target_minor IS NULL)"),
)

UNSETTLED_SQL = f"""
    CREATE FUNCTION public.ledger_fx_unsettled(p_streamer uuid, p_as_of timestamptz)
    RETURNS TABLE (o_donation_id uuid, o_currency character(3), o_provisional_inr_paise bigint)
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        -- L-FX-1: a provisional conversion not yet explained by settlement blocks its donation's payout
        SELECT f.donation_id, f.currency, f.amount_inr_paise FROM public.ledger_fx_provisional f
        WHERE f.streamer_id = p_streamer AND f.recorded_at <= p_as_of
          AND NOT EXISTS (SELECT 1 FROM public.ledger_entries l WHERE l.donation_id = f.donation_id
                          AND l.entry_kind = '{FX_KIND}' AND l.posted_at <= p_as_of)
        ORDER BY f.donation_id
    $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        g text;
        p text;
        f text;
        bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY['hyperchat_app', 'hyperchat_worker', 'hyperchat_auth', 'hyperchat_lifecycle',
                                 'hyperchat_stepup', 'hyperchat_readonly', 'hyperchat_payrecovery',
                                 'hyperchat_paymonitor', 'hyperchat_alertdelivery', 'hyperchat_rates', 'hyperchat_ledger',
                                 'hyperchat_invoice_scan',
                                 'public'] LOOP
            FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                IF has_table_privilege(g, 'public.ledger_fx_provisional', p)
                   <> (g = 'hyperchat_readonly' AND p = 'SELECT') THEN
                    bad := bad || format('%s %s on ledger_fx_provisional', g, p);
                END IF;
            END LOOP;
            FOREACH f IN ARRAY ARRAY['{POST}', '{PENDING}', '{UNSETTLED}'] LOOP
                IF has_function_privilege(g, f, 'EXECUTE')
                   <> (g = 'hyperchat_ledger' AND f IN ('{POST}', '{PENDING}')) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0083 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def _checks(which: int) -> None:
    for name, *defs in CHECKS:
        # IF EXISTS only for 0083's own constraint: a renamed 0067 constraint must stop the migration, not linger
        op.execute(f"ALTER TABLE public.ledger_entries DROP CONSTRAINT {'IF EXISTS ' if defs[0] is None else ''}{name}")
        if defs[which] is not None:
            op.execute(f"ALTER TABLE public.ledger_entries ADD CONSTRAINT {name} CHECK ({defs[which]})")


def upgrade() -> None:
    _checks(1)
    op.execute(FX_TABLE_SQL)
    op.execute("CREATE INDEX ledger_fx_provisional_streamer_idx ON public.ledger_fx_provisional (streamer_id)")
    op.execute("CREATE TRIGGER ledger_fx_provisional_append_only BEFORE UPDATE OR DELETE ON public.ledger_fx_provisional "
               "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute("CREATE TRIGGER ledger_fx_provisional_append_only_truncate BEFORE TRUNCATE "
               "ON public.ledger_fx_provisional FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    for sql in (POST_SQL, PENDING_SQL, UNSETTLED_SQL):
        op.execute(sql)
    # privileges: 0007's default privileges gave the runtime roles DML; revoke, then grant exactly
    op.execute(f"REVOKE ALL ON public.ledger_fx_provisional FROM {EVERYONE}")
    op.execute("GRANT SELECT ON public.ledger_fx_provisional TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {POST}, {PENDING}, {UNSETTLED} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {POST}, {PENDING} TO hyperchat_ledger")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.ledger_fx_provisional)
               OR EXISTS (SELECT 1 FROM public.ledger_entries WHERE provider <> 'razorpay' OR entry_kind = '{FX_KIND}') THEN
                RAISE EXCEPTION 'downgrade of 0083 refused: Stripe ledger entries or FX records exist (rollback of a '
                                'deployed ledger is a restore)';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {PENDING}, {POST}, {UNSETTLED}")
    op.execute("DROP TABLE public.ledger_fx_provisional")
    _checks(0)
