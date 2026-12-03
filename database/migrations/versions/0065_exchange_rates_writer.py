"""Exchange-rate writer hardening (T04 finding F-1; owner decision F1-1 approved 2026-12-03 with ten requirements).

Revision ID: 0065
Revises: 0064

0050's exchange_rates_record was EXECUTE hyperchat_app, the API's and the worker's credential, and refused only a move
of 25 % or more against the newest row and a second row within 20 hours: a stolen API credential could walk the rates
about 25 % a day, compounding, into every non-INR donation's amount_inr (0056 binds it to the newest fresh row), so
into creator credit, donor totals, goals and leaderboards. This migration:

The writer's role. hyperchat_rates (deploy/postgres/roles.sql: LOGIN NOINHERIT, no memberships, mapped only to its own
OS user; deploy/systemd/hyperchat[-prod]-rates.* run python -m app.public.exchange_rates) gets USAGE on schema public,
EXECUTE on exchange_rates_record and exchange_rates_report_failure, and SELECT on exchange_rates. hyperchat_app loses
EXECUTE on the writer. Nothing else: no table write right, no alert writer. The migration stops, changing nothing,
while the role is missing (roles.sql runs first, as for 0053 and 0054).

exchange_rates_record(p_rate_date, usd .. php) -> bigint, under one advisory lock (one writer at a time):
* malformed input (NULL, zero, negative, NaN, +-Infinity) raises check_violation, as since 0052; a second VERSION
  within MIN_INTERVAL (20 h) of the newest version's first fetch raises check_violation, as since 0050;
* publication date (rate_date, the ECB's) versus fetch time (fetched_at: the version's first fetch; confirmed_at: the
  last fetch that saw it, new here): the same publication date with the same rates, as on a weekend or an ECB
  holiday, is no new version: confirmed_at moves to now() and the newest row's id is returned (no alert);
* refused, with one protected exchange_rates_refused alert (its reason as the code, once a day per reason) and NULL
  returned (a RAISE would roll the alert back):
    future_date      a publication date after today (UTC) (0056's freshness reads rate_date)
    historical_date  a publication date more than DATE_WINDOW_DAYS (7) before today
    older_than_newest a publication date before the newest version's
    republished_changed  the newest version's publication date with other rates
    no_reference     an empty table: the first version is an audited owner override (docs/payments-api.md)
    moved_<cur>      a move of MAX_MOVE_ROW (10 %) or more in a currency against the newest version
    anchor_moved_<cur> a move of MAX_MOVE_ANCHOR (15 %) or more against the REFERENCE;
* the reference: the newest version first fetched ANCHOR_DAYS (7) or more days ago; with a shorter history, the oldest
  version; and if an owner override was entered after that row, the newest override (a sanctioned move resets it).
  An empty table has none, and nothing passes without one;
* a recorded version that moved ALERT_MOVE (5 %) or more against the reference writes one exchange_rates_recorded_move
  alert.

Protected alerts. Every exchange-rate alert above is written by a definer of this migration, as the owner, never
through system_alert_record: no runtime role can write, forge, rate-spend or suppress them (they are not on that
writer's allow-list and do not share its hourly budget). exchange_rates_report_failure(p_code) (hyperchat_rates)
records a failed fetch in the owner-only exchange_rate_fetch_failures; FAILURES_ALERT_AT (3) failures since the last
confirmed fetch within a day raise exchange_rates_fetch_failing. exchange_rates_check_stale() (hyperchat_rates and
hyperchat_app, so the worker checks even while the rates unit is down; it derives the fact itself and only dedupes)
raises exchange_rates_not_current once a day while the newest version was confirmed more than STALE_DAYS (3) days ago or no
version exists. An owner override (a direct INSERT with source 'owner_override', as the owner) is audited: the AFTER
INSERT trigger exchange_rates_override_audit writes exchange_rates_owner_override (who, which row, the move).

Not touched: donations and their snapshots (exchange_rate_inr, exchange_rate_id, amount_inr), credits and balances;
no row is ever recalculated. These are provisional checkout rates; settlement FX is the ledger's (GP PDP v1.2).

system_alert_record (0054) is re-created (CREATE OR REPLACE, same owner, search path and ACL) without the old
fetcher's kinds exchange_rates_rejected / _stale / _moved: nothing writes them any more, and no runtime role can forge
an exchange-rate alert through it. Their old rows stay.

Downgrade refuses while system_alerts holds rows of the protected kinds above (archive and delete them first). It then
restores 0054's exact system_alert_record body, 0052's writer body and 0050's grant (EXECUTE back to hyperchat_app),
drops what 0065 added (confirmed_at with it) and revokes the role's rights. The rate rows stay.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None

ROLE = "hyperchat_rates"
CURRENCIES = ("usd", "eur", "gbp", "aed", "aud", "cad", "php")  # 0050 CURRENCIES (INR per unit; INR itself is 1)
MAX_MOVE_ROW = "0.10"  # F1-1: against the newest version (0050: 0.25); app.public.exchange_rates.MAX_MOVE
MAX_MOVE_ANCHOR = "0.15"  # F1-1: against the reference; app.public.exchange_rates.MAX_MOVE_ANCHOR
ALERT_MOVE = "0.05"  # F1-1: a recorded move against the reference that alerts
ANCHOR_DAYS = 7  # F1-1: the reference's age; app.public.exchange_rates.ANCHOR_AGE
DATE_WINDOW_DAYS = 7  # app.public.exchange_rates.MAX_AGE: a publication date older than this is historical
MIN_INTERVAL = "20 hours"  # 0050, unchanged: between two versions' first fetches
STALE_DAYS = 3  # app.public.exchange_rates.STALE_AFTER: since the newest version was last confirmed
FAILURES_ALERT_AT = 3  # failed fetches since the last confirmed fetch (within a day) that alert
ALERT_SOURCE = "exchange_rates"
KINDS = ("exchange_rates_recorded_move", "exchange_rates_refused", "exchange_rates_not_current",
         "exchange_rates_fetch_failing", "exchange_rates_owner_override")  # app.alerts.DB_ONLY_KINDS
RECORD = "public.exchange_rates_record(date, numeric, numeric, numeric, numeric, numeric, numeric, numeric)"
REPORT = "public.exchange_rates_report_failure(text)"
STALE = "public.exchange_rates_check_stale()"
ALERT = "public.exchange_rates_alert(text, text, jsonb, boolean)"
AUDIT = "public.exchange_rates_override_audit()"
EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_readonly, "
            "hyperchat_stepup, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, "
            f"{ROLE}, PUBLIC")
SEC = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"


def _sibling(name: str) -> types.ModuleType:
    (path,) = pathlib.Path(__file__).parent.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name}_for_rates_writer", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# 0054's runtime alert writer loses the old fetcher's kinds (requirement 6: no runtime role forges a rate alert)
OLD_KINDS = ("exchange_rates_rejected", "exchange_rates_stale", "exchange_rates_moved")
_ALERT_CREATE = "CREATE FUNCTION public.system_alert_record("
_RECORD_0054 = _sibling("0054").RECORD_SQL
assert _RECORD_0054.count(_ALERT_CREATE) == 1
ALERT_RECORD_0054 = _RECORD_0054.replace(_ALERT_CREATE, "CREATE OR REPLACE FUNCTION public.system_alert_record(")
ALERT_RECORD_NEW = ALERT_RECORD_0054
for _kind in OLD_KINDS:
    for _then in ("'worker'", "'error'"):  # its source and its severity CASE arms
        _arm = f" WHEN '{_kind}' THEN {_then}"
        assert ALERT_RECORD_NEW.count(_arm) == 1, _arm
        ALERT_RECORD_NEW = ALERT_RECORD_NEW.replace(_arm, "")
    assert _kind not in ALERT_RECORD_NEW


def _moved(row: str, bound: str) -> str:
    return " OR ".join(f"abs(p_{c} / {row}.{c} - 1) >= {bound}" for c in CURRENCIES)


def _first_moved(row: str, bound: str) -> str:
    """The first currency (in CURRENCIES order) that moved `bound` or more against `row`, else NULL."""
    return "CASE " + " ".join(f"WHEN abs(p_{c} / {row}.{c} - 1) >= {bound} THEN '{c}'" for c in CURRENCIES) + " END"


def _moves(row: str) -> str:
    return ", ".join(f"'{c}', round((p_{c} / {row}.{c} - 1) * 100, 2)::text" for c in CURRENCIES)


_FINITE = " OR ".join(f"p_{c} IS NULL OR NOT (p_{c} > 0 AND p_{c} < 'Infinity'::numeric)" for c in CURRENCIES)
_SAME = " AND ".join(f"round(p_{c}, 6) = prev.{c}" for c in CURRENCIES)

# the one place an exchange-rate alert row is written: owner-only, called by this migration's definers and trigger
ALERT_SQL = f"""
    CREATE FUNCTION {ALERT.replace("(text, text, jsonb, boolean)",
                                   "(p_kind text, p_code text, p_context jsonb, p_once_a_day boolean)")}
    RETURNS boolean LANGUAGE plpgsql {SEC} AS $$
    BEGIN
        IF p_kind NOT IN {"(" + ", ".join(f"'{k}'" for k in KINDS) + ")"} OR p_code !~ '^[a-z0-9_]{{1,64}}$' THEN
            RAISE EXCEPTION 'exchange_rates_alert: an exchange-rate kind and a reason code'
                USING ERRCODE = 'invalid_parameter_value';
        END IF;
        PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:exchange-rates-alert:' || p_kind || ':' || p_code, 0));
        IF p_once_a_day AND EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.source = '{ALERT_SOURCE}'
                AND a.context ->> 'kind' = p_kind AND a.message = p_code AND a.created_at > now() - interval '1 day') THEN
            RETURN false;  -- once a day per kind and reason: a stuck condition does not flood the channel
        END IF;
        INSERT INTO public.system_alerts (source, severity, message, context)
        VALUES ('{ALERT_SOURCE}', CASE WHEN p_kind = 'exchange_rates_owner_override' THEN 'warning' ELSE 'error' END,
                p_code, pg_catalog.jsonb_build_object('kind', p_kind) || COALESCE(p_context, '{{}}'::jsonb));
        RETURN true;
    END $$
"""

RECORD_NEW = f"""
    CREATE OR REPLACE FUNCTION public.exchange_rates_record(p_rate_date date, {", ".join(f"p_{c} numeric" for c in CURRENCIES)})
    RETURNS bigint LANGUAGE plpgsql {SEC} AS $$
    DECLARE prev public.exchange_rates; base public.exchange_rates; ref public.exchange_rates; new_id bigint;
            today date := (pg_catalog.now() AT TIME ZONE 'UTC')::date; refusal text; cur text;
    BEGIN
        IF p_rate_date IS NULL OR {_FINITE} THEN
            RAISE EXCEPTION 'exchange rates refused: a missing, non-positive or non-finite rate' USING ERRCODE = 'check_violation';
        END IF;
        PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:exchange-rates-record', 0));  -- one writer at a time
        SELECT * INTO prev FROM public.exchange_rates ORDER BY id DESC LIMIT 1;
        -- a weekend or holiday republication: the same publication date and rates are no new version
        IF prev.id IS NOT NULL AND p_rate_date = prev.rate_date AND {_SAME} THEN
            UPDATE public.exchange_rates SET confirmed_at = now() WHERE id = prev.id;
            RETURN prev.id;
        END IF;
        refusal := CASE
            WHEN p_rate_date > today THEN 'future_date'
            WHEN p_rate_date < today - {DATE_WINDOW_DAYS} THEN 'historical_date'
            WHEN prev.id IS NULL THEN 'no_reference'
            WHEN p_rate_date < prev.rate_date THEN 'older_than_newest'
            WHEN p_rate_date = prev.rate_date THEN 'republished_changed'
        END;
        IF refusal IS NULL AND prev.fetched_at > now() - interval '{MIN_INTERVAL}' THEN
            RAISE EXCEPTION 'exchange rates refused: the newest version is less than {MIN_INTERVAL} old'
                USING ERRCODE = 'check_violation';
        END IF;
        IF refusal IS NULL THEN
            cur := {_first_moved("prev", MAX_MOVE_ROW)};
            refusal := 'moved_' || cur;
        END IF;
        IF refusal IS NULL THEN
            -- the reference: the newest version first fetched {ANCHOR_DAYS}+ days ago, else (a shorter history) the
            -- oldest; an owner override entered after it takes its place
            SELECT * INTO base FROM public.exchange_rates WHERE fetched_at <= now() - interval '{ANCHOR_DAYS} days'
            ORDER BY id DESC LIMIT 1;
            IF base.id IS NULL THEN
                SELECT * INTO base FROM public.exchange_rates ORDER BY id LIMIT 1;
            END IF;
            SELECT * INTO ref FROM public.exchange_rates WHERE source = 'owner_override' AND id > base.id
            ORDER BY id DESC LIMIT 1;
            IF ref.id IS NULL THEN
                ref := base;
            END IF;
            cur := {_first_moved("ref", MAX_MOVE_ANCHOR)};
            refusal := 'anchor_moved_' || cur;
        END IF;
        IF refusal IS NOT NULL THEN
            PERFORM public.exchange_rates_alert('exchange_rates_refused', refusal, pg_catalog.jsonb_build_object(
                'rate_date', p_rate_date::text, 'newest_id', prev.id::text, 'reference_id', ref.id::text), true);
            RETURN NULL;
        END IF;
        INSERT INTO public.exchange_rates (rate_date, source, {", ".join(CURRENCIES)})
        VALUES (p_rate_date, 'frankfurter_ecb', {", ".join(f"round(p_{c}, 6)" for c in CURRENCIES)})
        RETURNING id INTO new_id;
        IF {_moved("ref", ALERT_MOVE)} THEN
            PERFORM public.exchange_rates_alert('exchange_rates_recorded_move', 'recorded_move',
                pg_catalog.jsonb_build_object('rate_id', new_id::text, 'reference_id', ref.id::text,
                    'rate_date', p_rate_date::text, 'reference_date', ref.rate_date::text)
                || pg_catalog.jsonb_build_object({_moves("ref")}), false);
        END IF;
        RETURN new_id;
    END $$
"""

REPORT_SQL = f"""
    CREATE FUNCTION {REPORT.replace("(text)", "(p_code text)")} RETURNS boolean LANGUAGE plpgsql {SEC} AS $$
    DECLARE last_ok timestamptz; n bigint;
    BEGIN
        IF p_code IS NULL OR p_code !~ '^[a-z0-9_]{{1,64}}$' THEN
            RAISE EXCEPTION 'exchange_rates_report_failure: a reason code' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        INSERT INTO public.exchange_rate_fetch_failures (code) VALUES (p_code);
        DELETE FROM public.exchange_rate_fetch_failures WHERE failed_at < now() - interval '30 days';
        SELECT max(confirmed_at) INTO last_ok FROM public.exchange_rates;
        SELECT count(*) INTO n FROM public.exchange_rate_fetch_failures
        WHERE failed_at > GREATEST(COALESCE(last_ok, '-infinity'::timestamptz), now() - interval '1 day');
        PERFORM public.exchange_rates_check_stale();
        IF n >= {FAILURES_ALERT_AT} THEN
            RETURN public.exchange_rates_alert('exchange_rates_fetch_failing', p_code,
                pg_catalog.jsonb_build_object('failures', n), true);
        END IF;
        RETURN false;
    END $$
"""

STALE_SQL = f"""
    CREATE FUNCTION {STALE} RETURNS boolean LANGUAGE plpgsql {SEC} AS $$
    DECLARE newest public.exchange_rates;
    BEGIN
        SELECT * INTO newest FROM public.exchange_rates ORDER BY id DESC LIMIT 1;
        IF newest.id IS NULL THEN
            RETURN public.exchange_rates_alert('exchange_rates_not_current', 'no_rates', '{{}}'::jsonb, true);
        END IF;
        IF newest.confirmed_at < now() - interval '{STALE_DAYS} days' THEN
            RETURN public.exchange_rates_alert('exchange_rates_not_current', 'not_confirmed',
                pg_catalog.jsonb_build_object('rate_id', newest.id::text, 'rate_date', newest.rate_date::text,
                                              'confirmed_at', newest.confirmed_at::text), true);
        END IF;
        RETURN false;
    END $$
"""

AUDIT_SQL = f"""
    CREATE FUNCTION {AUDIT} RETURNS trigger LANGUAGE plpgsql {SEC} AS $$
    DECLARE prev public.exchange_rates; p_usd numeric := NEW.usd; p_eur numeric := NEW.eur; p_gbp numeric := NEW.gbp;
            p_aed numeric := NEW.aed; p_aud numeric := NEW.aud; p_cad numeric := NEW.cad; p_php numeric := NEW.php;
    BEGIN
        SELECT * INTO prev FROM public.exchange_rates WHERE id < NEW.id ORDER BY id DESC LIMIT 1;
        PERFORM public.exchange_rates_alert('exchange_rates_owner_override', 'owner_override',
            pg_catalog.jsonb_build_object('rate_id', NEW.id::text, 'rate_date', NEW.rate_date::text,
                'previous_id', prev.id::text, 'by', session_user::text,
                'operator', left(COALESCE(NULLIF(btrim(current_setting('hyperchat.operator', true)), ''), '-'), 64))
            || CASE WHEN prev.id IS NULL THEN '{{}}'::jsonb ELSE pg_catalog.jsonb_build_object({_moves("prev")}) END,
            false);
        RETURN NULL;
    END $$
"""


def upgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}') THEN
                RAISE EXCEPTION '0065 stopped: role {ROLE} does not exist; run deploy/postgres/roles.sql first '
                                '(nothing was changed)';
            END IF;
        END $$
    """)
    # publication date vs fetch time: fetched_at stays the version's first fetch; confirmed_at its last
    op.execute("ALTER TABLE public.exchange_rates ADD COLUMN confirmed_at timestamptz")
    op.execute("UPDATE public.exchange_rates SET confirmed_at = fetched_at")
    op.execute("ALTER TABLE public.exchange_rates ALTER COLUMN confirmed_at SET NOT NULL, "
               "ALTER COLUMN confirmed_at SET DEFAULT now(), "
               "ADD CONSTRAINT exchange_rates_confirmed_after_fetch CHECK (confirmed_at >= fetched_at)")
    op.execute("""
        CREATE TABLE public.exchange_rate_fetch_failures (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            failed_at timestamptz NOT NULL DEFAULT now(),
            code text NOT NULL CHECK (code ~ '^[a-z0-9_]{1,64}$')
        )
    """)
    op.execute("CREATE INDEX exchange_rate_fetch_failures_at_idx ON public.exchange_rate_fetch_failures (failed_at)")
    for sql in (ALERT_SQL, RECORD_NEW, STALE_SQL, REPORT_SQL, AUDIT_SQL):
        op.execute(sql)
    op.execute(ALERT_RECORD_NEW)  # CREATE OR REPLACE: owner, search path and ACL stay 0054's
    op.execute("CREATE TRIGGER exchange_rates_override_audit AFTER INSERT ON public.exchange_rates FOR EACH ROW "
               "WHEN (NEW.source = 'owner_override') EXECUTE FUNCTION public.exchange_rates_override_audit()")
    # privileges: the failure log is the owner's alone (0007's defaults gave app and worker DML)
    op.execute(f"REVOKE ALL ON public.exchange_rate_fetch_failures FROM {EVERYONE}")
    op.execute(f"REVOKE ALL ON SEQUENCE public.exchange_rate_fetch_failures_id_seq FROM {EVERYONE}")
    op.execute(f"REVOKE ALL ON FUNCTION {RECORD}, {REPORT}, {STALE}, {ALERT}, {AUDIT} FROM {EVERYONE}")
    op.execute(f"GRANT USAGE ON SCHEMA public TO {ROLE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RECORD}, {REPORT} TO {ROLE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {STALE} TO {ROLE}, hyperchat_app")  # the worker's watchdog too
    op.execute(f"GRANT SELECT ON public.exchange_rates TO {ROLE}")
    # re-read what was granted: the writer is the new role's alone, and the role holds nothing else
    op.execute(f"""
        DO $$
        BEGIN
            IF has_function_privilege('hyperchat_app', '{RECORD}', 'EXECUTE')
               OR has_function_privilege('hyperchat_worker', '{RECORD}', 'EXECUTE')
               OR has_function_privilege('public', '{RECORD}', 'EXECUTE')
               OR NOT has_function_privilege('{ROLE}', '{RECORD}', 'EXECUTE')
               OR has_function_privilege('hyperchat_app', '{REPORT}', 'EXECUTE')
               OR has_function_privilege('{ROLE}', '{ALERT}', 'EXECUTE')
               OR has_function_privilege('hyperchat_app', '{ALERT}', 'EXECUTE')
               OR has_function_privilege('{ROLE}', 'public.system_alert_record(text, text, text, jsonb)', 'EXECUTE')
               OR EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members m JOIN pg_catalog.pg_roles a ON a.oid = m.member
                          JOIN pg_catalog.pg_roles b ON b.oid = m.roleid WHERE '{ROLE}' IN (a.rolname, b.rolname))
               OR has_schema_privilege('{ROLE}', 'public', 'CREATE')
               OR EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                          WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'S')
                            AND (has_table_privilege('{ROLE}', c.oid, 'INSERT') OR has_table_privilege('{ROLE}', c.oid, 'UPDATE')
                                 OR has_table_privilege('{ROLE}', c.oid, 'DELETE') OR has_table_privilege('{ROLE}', c.oid, 'TRUNCATE')
                                 OR (has_table_privilege('{ROLE}', c.oid, 'SELECT') AND c.relname <> 'exchange_rates')))
               OR has_table_privilege('hyperchat_app', 'public.exchange_rate_fetch_failures', 'SELECT') THEN
                RAISE EXCEPTION '0065 stopped: the exchange-rate writer or {ROLE} holds rights beyond the design';
            END IF;
        END $$
    """)


def downgrade() -> None:
    # 0054's writer and app.alerts before 0065 know none of the protected kinds: refuse while their rows exist
    kinds = ", ".join(f"'{k}'" for k in KINDS)
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.system_alerts WHERE context ->> 'kind' IN ({kinds})) THEN
                RAISE EXCEPTION '0065 downgrade refused: system_alerts holds rows of the 0065 exchange-rate kinds; '
                                'archive and delete them as the owner first (nothing was changed)'
                    USING ERRCODE = 'object_in_use';
            END IF;
        END $$
    """)
    op.execute(ALERT_RECORD_0054)  # 0054's exact body: the old fetcher kinds back on its allow-list
    op.execute(f"REVOKE SELECT ON public.exchange_rates FROM {ROLE}")
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {ROLE}")
    op.execute("DROP TRIGGER exchange_rates_override_audit ON public.exchange_rates")
    op.execute(f"DROP FUNCTION {AUDIT}, {REPORT}, {STALE}")
    op.execute(_sibling("0052")._rates_0052())  # 0052's writer body (0050 plus the finite-rate refusal)
    op.execute(f"DROP FUNCTION {ALERT}")
    op.execute(f"REVOKE ALL ON FUNCTION {RECORD} FROM {ROLE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RECORD} TO hyperchat_app")
    op.execute("DROP TABLE public.exchange_rate_fetch_failures")
    op.execute("ALTER TABLE public.exchange_rates DROP CONSTRAINT exchange_rates_confirmed_after_fetch, "
               "DROP COLUMN confirmed_at")
