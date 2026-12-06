"""Partner Program: international agency support (Partner item 14; PDP v2.0 §2 "global applications and dashboards
from launch, payouts enabled by country after verification", §5.3 currency-specific precision, never INR-assumed).
Fail-closed: NO COUNTRY IS ENABLED, so no agency can be verified (F2) or paid (F4).

Revision ID: 0089  (provisional; the coordinator grants the final number at PR open, after the Partner 0078-0082 lane)
Revises: 0077 (stand-in: it stacks on the Partner head 0082 before it opens)

* agency_currency_precision: the currencies agency money may use and their minor-unit digits (0..3). Seeded with the
  two-decimal currencies V2 already handles (app/payments/stripe.py TWO_DECIMAL). A threshold or an invoice in any other
  currency is refused by a trigger on both tables (the routes ask first and answer 'unknown_currency'), closing 0074's
  regex-only check. Append-only; the database owner adds a currency.
* agency_payout_countries: per country, whether agency payouts are enabled and in which currencies, the verification
  fields that country requires (F2 reads them) and the evidence for the decision (corridor, bank route, KYB, tax
  counsel). The newest row per country is in force; NO ROW = disabled. Append-only, written only by the database owner
  (the owner-only DB record pattern approved 2026-12-05 for OD-P8-2 / OD-P5). Shipped with NO rows: every country is
  disabled until the G2 / tax evidence exists.
* agency_payout_availability(agency) (STABLE definer, EXECUTE hyperchat_app): available, reason ('not_found' |
  'country_not_enabled' | 'ok') and the enabled currencies. The portal shows "payments not yet available in your
  country" from it; it never returns evidence or required fields.

Submission stays open in a country without payouts (coordinator Q7, 2026-12-06): invoices are reviewed, never paid.
Downgrade refuses while any country row or a non-seed currency exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0089"
down_revision = "0077"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0089", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUNTIME = _load("0070_agency_termination.py").RUNTIME
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))
SEED = ("AED", "AUD", "CAD", "EUR", "GBP", "INR", "PHP", "USD")  # app.payments.stripe.TWO_DECIMAL, all 2 digits
TABLES = ("agency_currency_precision", "agency_payout_countries")
AVAILABILITY = "public.agency_payout_availability(uuid)"
INTERNAL = ("public.agency_currency_known()", "public.agency_payout_countries_check()")
_Q = lambda xs: ", ".join(f"'{x}'" for x in xs)  # noqa: E731

TABLE_SQL = """
    CREATE TABLE public.agency_currency_precision (
        currency text PRIMARY KEY CHECK (currency ~ '^[A-Z]{3}$'),
        minor_digits smallint NOT NULL CHECK (minor_digits BETWEEN 0 AND 3),
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE public.agency_payout_countries (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        country_code text NOT NULL CHECK (country_code ~ '^[A-Z]{2}$'),
        payouts_enabled boolean NOT NULL,
        currencies text[] NOT NULL DEFAULT '{}',
        required_fields jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(required_fields) = 'object'),
        evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence) = 'object' AND evidence <> '{}'::jsonb),
        reason text NOT NULL CHECK (char_length(btrim(reason)) BETWEEN 1 AND 500),
        recorded_by text NOT NULL CHECK (char_length(btrim(recorded_by)) BETWEEN 1 AND 100),
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        CHECK (NOT payouts_enabled OR cardinality(currencies) > 0)
    );
    CREATE INDEX agency_payout_countries_idx ON public.agency_payout_countries (country_code, created_at)
"""

# A country row's currencies must be known (array elements cannot be FK-checked); a threshold or invoice currency too.
CHECK_SQL = """
    CREATE FUNCTION public.agency_payout_countries_check() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF EXISTS (SELECT 1 FROM unnest(NEW.currencies) c
                   WHERE c IS NULL OR NOT EXISTS (SELECT 1 FROM public.agency_currency_precision p WHERE p.currency = c))
           OR cardinality(NEW.currencies) <> (SELECT count(DISTINCT c) FROM unnest(NEW.currencies) c) THEN
            RAISE EXCEPTION 'agency payout country %: unknown or repeated currency', NEW.country_code
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END $$;
    CREATE FUNCTION public.agency_currency_known() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.agency_currency_precision WHERE currency = NEW.currency) THEN
            RAISE EXCEPTION 'unknown_currency: % is not an agency currency', NEW.currency
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END $$
"""

AVAILABILITY_SQL = f"""
    CREATE FUNCTION public.agency_payout_availability(p_agency uuid)
    RETURNS TABLE (o_available boolean, o_reason text, o_currencies text[]) LANGUAGE sql STABLE {DEFINER} AS $$
        SELECT COALESCE(c.payouts_enabled, false),
               CASE WHEN g.id IS NULL THEN 'not_found' WHEN c.payouts_enabled THEN 'ok'
                    ELSE 'country_not_enabled' END,
               CASE WHEN c.payouts_enabled THEN c.currencies ELSE '{{}}'::text[] END
        FROM (SELECT 1) one
        LEFT JOIN public.agencies g ON g.id = p_agency
        LEFT JOIN LATERAL (SELECT x.payouts_enabled, x.currencies FROM public.agency_payout_countries x
                           WHERE x.country_code = g.country_code ORDER BY x.created_at DESC, x.id DESC LIMIT 1) c ON true
    $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; t text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_Q(RUNTIME)}, 'public'] LOOP
            FOREACH t IN ARRAY ARRAY[{_Q(TABLES)}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p)
                       <> (p = 'SELECT' AND (g = 'hyperchat_readonly'
                                             OR (g = 'hyperchat_app' AND t = 'agency_currency_precision'))) THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{_Q((AVAILABILITY, *INTERNAL))}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app' AND f = '{AVAILABILITY}') THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0089 stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(TABLE_SQL)
    op.execute("INSERT INTO public.agency_currency_precision (currency, minor_digits) VALUES "
               + ", ".join(f"('{c}', 2)" for c in SEED))
    op.execute(CHECK_SQL)
    op.execute("CREATE TRIGGER agency_payout_countries_check BEFORE INSERT ON public.agency_payout_countries "
               "FOR EACH ROW EXECUTE FUNCTION public.agency_payout_countries_check()")
    for t in ("agency_invoice_thresholds", "agency_invoices"):
        op.execute(f"CREATE TRIGGER {t}_currency_known BEFORE INSERT ON public.{t} "
                   "FOR EACH ROW EXECUTE FUNCTION public.agency_currency_known()")
    # append-only for every role, the owner too: the ledger's own guard function (0067), unchanged
    for t in TABLES:
        op.execute(f"CREATE TRIGGER {t}_append_only BEFORE UPDATE OR DELETE ON public.{t} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {t}_append_only_truncate BEFORE TRUNCATE ON public.{t} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(AVAILABILITY_SQL)
    # 0007's default privileges gave app and worker full DML on new tables; take it back
    op.execute(f"REVOKE ALL ON {', '.join('public.' + t for t in TABLES)} FROM {EVERYONE}")
    op.execute("GRANT SELECT ON public.agency_currency_precision TO hyperchat_app")
    op.execute(f"GRANT SELECT ON {', '.join('public.' + t for t in TABLES)} TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join((AVAILABILITY, *INTERNAL))} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {AVAILABILITY} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        DECLARE n bigint;
        BEGIN
            SELECT (SELECT count(*) FROM public.agency_payout_countries)
                 + (SELECT count(*) FROM public.agency_currency_precision
                    WHERE currency NOT IN ({_Q(SEED)}) OR minor_digits <> 2) INTO n;
            IF n > 0 THEN
                RAISE EXCEPTION 'downgrade of 0089 stopped: % country or currency row(s) (nothing was changed); '
                                'the operational rollback is a restore', n;
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {AVAILABILITY}")
    for t in ("agency_invoice_thresholds", "agency_invoices"):
        op.execute(f"DROP TRIGGER {t}_currency_known ON public.{t}")
    op.execute("DROP TABLE public.agency_payout_countries, public.agency_currency_precision")
    op.execute(f"DROP FUNCTION {', '.join(INTERNAL)}")
