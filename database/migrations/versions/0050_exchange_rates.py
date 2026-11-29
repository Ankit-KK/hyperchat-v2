"""Live exchange rates (owner 2026-11-29): the ECB's daily reference rates, fetched by the worker, replace the fixed
table, and each donation keeps the rate it was priced with.

Revision ID: 0050
Revises: 0049

* public.exchange_rates: one row per successful fetch (append-only), INR per one unit of each supported currency
  (app.public.pricing.EXCHANGE_RATES_TO_INR's keys; INR is 1 and not stored), the ECB publication date, the source and
  the fetch time. The newest row (highest id) prices the donation page (E2) and checkout. An empty table means the
  built-in fixed table, which is therefore only the first-boot value until the first fetch (no seed row: the cutover
  ETL loads into a fresh database, etl.rehearsal.prepare_target).
* public.exchange_rates_record(...): the only write for the runtime roles (the worker connects as hyperchat_app). It
  refuses, with check_violation, a non-positive rate, a row within 20 hours of the newest one (the worker fetches once a
  day; this keeps repeated calls from walking the rates in 25 % steps), or a move of 25 % or more from the newest row.
  The owner is the override for a real move that large: a direct INSERT with source 'owner_override'
  (docs/payments-api.md).
* donations.exchange_rate_inr (INR per unit at checkout, 1 for INR) and donations.exchange_rate_id (the row it came
  from; NULL = the built-in table): set by checkout, NULL for older and imported rows. The CHECK
  donations_exchange_rate_snapshot keeps the audit identity amount_inr = round(amount x exchange_rate_inr, 2) and a
  reference only with a value. A CHECK, not a trigger (the PAY-15 verifier pins donations' trigger set).
No PAY-15 table, trigger or pinned function changes; amount_inr keeps its meaning (every total, goal and leaderboard
reads it).

Downgrade drops the CHECK, the two donation columns, the function and the table (the snapshots are lost with them;
amount_inr stays).
"""

from alembic import op

revision = "0050"
down_revision = "0049"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_readonly, "
            "hyperchat_stepup, PUBLIC")
CURRENCIES = ("usd", "eur", "gbp", "aed", "aud", "cad", "php")  # INR per unit; INR itself is 1
RECORD = "public.exchange_rates_record(date, numeric, numeric, numeric, numeric, numeric, numeric, numeric)"
CHECK = "donations_exchange_rate_snapshot"
MAX_MOVE = "0.25"  # app.public.exchange_rates.MAX_MOVE
MIN_INTERVAL = "20 hours"  # below app.public.exchange_rates.FETCH_EVERY (24 h)


def upgrade() -> None:
    columns = ",\n".join(f"{c} numeric(14, 6) NOT NULL CHECK ({c} > 0)" for c in CURRENCIES)
    op.execute(f"""
        CREATE TABLE public.exchange_rates (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            fetched_at timestamptz NOT NULL DEFAULT now(),
            rate_date date NOT NULL,
            source text NOT NULL CHECK (source IN ('frankfurter_ecb', 'owner_override')),
            {columns}
        )
    """)
    params = ", ".join(f"p_{c} numeric" for c in CURRENCIES)
    moved = " OR ".join(f"abs(p_{c} / prev.{c} - 1) >= {MAX_MOVE}" for c in CURRENCIES)
    op.execute(f"""
        CREATE FUNCTION public.exchange_rates_record(p_rate_date date, {params}) RETURNS bigint
        LANGUAGE plpgsql {DEFINER} AS $$
        DECLARE prev public.exchange_rates; new_id bigint;
        BEGIN
            IF p_rate_date IS NULL
               OR {" OR ".join(f"p_{c} IS NULL OR p_{c} <= 0" for c in CURRENCIES)} THEN
                RAISE EXCEPTION 'exchange rates refused: a missing or non-positive rate' USING ERRCODE = 'check_violation';
            END IF;
            SELECT * INTO prev FROM public.exchange_rates ORDER BY id DESC LIMIT 1;
            IF FOUND AND prev.fetched_at > now() - interval '{MIN_INTERVAL}' THEN
                RAISE EXCEPTION 'exchange rates refused: the newest row is less than {MIN_INTERVAL} old'
                    USING ERRCODE = 'check_violation';
            END IF;
            IF FOUND AND ({moved}) THEN
                RAISE EXCEPTION 'exchange rates refused: a rate moved {MAX_MOVE.replace("0.", "")} %% or more from the newest row'
                    USING ERRCODE = 'check_violation';
            END IF;
            INSERT INTO public.exchange_rates (rate_date, source, {", ".join(CURRENCIES)})
            VALUES (p_rate_date, 'frankfurter_ecb', {", ".join(f"round(p_{c}, 6)" for c in CURRENCIES)})
            RETURNING id INTO new_id;
            RETURN new_id;
        END $$
    """)
    # 0007's defaults gave app and worker DML (and the identity sequence): the runtime roles only read the rates,
    # and write them through the function; readonly keeps its default SELECT
    op.execute("REVOKE ALL ON public.exchange_rates FROM hyperchat_app, hyperchat_worker")
    op.execute("REVOKE ALL ON SEQUENCE public.exchange_rates_id_seq FROM hyperchat_app, hyperchat_worker")
    op.execute("GRANT SELECT ON public.exchange_rates TO hyperchat_app")
    op.execute(f"REVOKE ALL ON FUNCTION {RECORD} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RECORD} TO hyperchat_app")

    op.execute("ALTER TABLE public.donations ADD COLUMN exchange_rate_inr numeric(14, 6), "
               "ADD COLUMN exchange_rate_id bigint, ADD CONSTRAINT donations_exchange_rate_id_fkey "
               "FOREIGN KEY (exchange_rate_id) REFERENCES public.exchange_rates (id)")
    op.execute(f"ALTER TABLE public.donations ADD CONSTRAINT {CHECK} CHECK (exchange_rate_inr IS NULL OR "
               "(exchange_rate_inr > 0 AND amount_inr = round(amount * exchange_rate_inr, 2)))")
    op.execute("ALTER TABLE public.donations ADD CONSTRAINT donations_exchange_rate_reference "
               "CHECK (exchange_rate_id IS NULL OR exchange_rate_inr IS NOT NULL)")


def downgrade() -> None:
    op.execute("ALTER TABLE public.donations DROP CONSTRAINT donations_exchange_rate_reference")
    op.execute(f"ALTER TABLE public.donations DROP CONSTRAINT {CHECK}")
    op.execute("ALTER TABLE public.donations DROP COLUMN exchange_rate_id, DROP COLUMN exchange_rate_inr")
    op.execute(f"DROP FUNCTION {RECORD}")
    op.execute("DROP TABLE public.exchange_rates")
