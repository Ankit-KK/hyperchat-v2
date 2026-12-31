"""Settlement sync controls: an authoritative per-provider switch, off by default, and the sync's states (owner round 13,
2026-12-20; S2 plan field 4).

Revision ID: 0156
Revises: 0155

NOTHING IS ENABLED HERE. No switch row is seeded, so every provider reads as disabled and the sync process cannot start a
run, apply a settlement or report a discrepancy until the owner records an 'enabled' row. Turning a provider on in any
environment is a separate owner go. Nothing here moves money: the sync stays read-only (0099).

Tables (owner-owned; append-only for every role, the owner too, by 0067's ledger_entries_append_only; hyperchat_readonly
SELECT only; no runtime role has any other right on them):
* ledger_settlement_sync_switches        the switch history: provider, enabled, the owner's reason, the owner's account
                                         and the passkey grant. The newest row of a provider is its switch; no row =
                                         disabled.
* ledger_settlement_sync_config_reports  what the sync unit last said about its own credentials for a provider (present
                                         or missing), written only when it differs from the newest report. The database
                                         cannot see the unit's environment: no report = unknown, never present.

Functions:
* ledger_settlement_sync_switch_set(provider, enabled, reason)  NEW, SECURITY DEFINER, EXECUTE hyperchat_app. NO ACTOR
      ARGUMENT: the actor is the user of the step-up grant (action ledger.settlement.sync.switch, target
      settlement-sync-switch:{provider}, params provider/enabled/reason) claimed by stepup_authorize, and a grant is
      REQUIRED whatever stepup_enforcement says (0082's rule: draft's NULL is 'step_up_required'). OWNER ONLY: the
      grant's user must be the account named by 0090's ledger_payout_approval_policy (the owner's one named account;
      'owner_unset' while none is recorded, 'owner_inactive' when it is not an active administrator, 'not_owner' for
      anyone else). A request for the value already in force answers 'unchanged' before any grant is needed. The
      caller rolls back on every answer but 'set'. It takes the provider's sync lock, so a switch never interleaves
      with a run's start.
* ledger_settlement_sync_config_report(provider, credentials_present)  NEW, SECURITY DEFINER, EXECUTE hyperchat_settle.
* ledger_settlement_sync_start   0099's text plus the gate: a disabled provider answers 'disabled' and nothing is
                                 written (a pending manual request stays pending).
* ledger_settlement_sync_apply   0155's text plus the gate: once the provider is disabled, the open run's next
                                 settlement answers 'disabled' and nothing is written; the process then ends the run
                                 as failed ('switched_off'), so the switch takes effect within one settlement.
* ledger_settlement_sync_report  0099's text plus the same gate.
* ledger_settlement_sync_request a disabled provider answers 'disabled' before any grant is needed; 'all' records a
                                 request for the enabled providers only.
* ledger_settlement_sync_check_stale  only an enabled provider can be stale, counted from the later of its last
                                 success and the time it was last enabled (a provider re-enabled after months is not
                                 stale at once; one enabled and never succeeding is). Its EXECUTE moves from
                                 the worker role to hyperchat_app, the role the worker process logs in as.
* ledger_settlement_sync_overview  re-created with the states as separate fields (several can hold at once):
      enabled, enabled_changed_at       the switch (false and null with no row)
      credentials, credentials_reported_at   present | missing | unknown (from the unit's newest report)
      running    the newest run event is 'started' and less than 30 minutes old (0099's retry window: after that,
                 start treats the run as dead and starts another)
      failed     the newest finished run failed
      stale      as check_stale: enabled and no success within its window
      never_run  no run was ever started
  and every earlier column unchanged.

The administrators' history: the switch gets no exemption. For it the reader hyperchat_history holds CREATE on the
schema inside this migration only, and from then on SELECT on four columns of the switch table. admin_closed_history is
dropped and created again from the text the earlier migrations left, with one more source, the switch table, and one
more output column, proof ('passkey' for a switch, null for every other source: they do not state it). Same arguments,
same owner (hyperchat_history), EXECUTE hyperchat_app only. hyperchat_history gets SELECT on four columns of the switch
table (provider, enabled, changed_by, changed_at), never the reason, the grant or the id, and no write. 'passkey' holds
for every row: grant_id is NOT NULL and UNIQUE, and the only writer takes changed_by from that grant
(test_history_role_db).

The approval's own session (owner 2026-12-23): switch_set and request check the administrator and the session the passkey
was given in again directly before their first write, with 0155's text: user row, then session row, FOR SHARE, after the
sync lock (switch_set; request takes none), then a new statement asks active, admin role, not revoked, neither expiry
reached by the clock. A revocation at the same time is waited for and seen, or waits itself. Only READ COMMITTED gives
that, so another isolation level is an error. This change does not claim
complete protection against concurrent changes; the documented limits are in the internal design record. A refusal is not_authorized, and the caller rolls back.

Concurrency and fail-closed: the switch is read inside the definers the sync process must call, under the provider's
sync lock for start, so the process cannot run against a disabled switch whatever its environment says, and the
overview reads the same rows. Missing configuration or authorization refuses: no switch row, no credentials, no owner
account, no grant.

The downgrade refuses while any switch row, configuration report or switch challenge exists; otherwise it restores
0099's (start, report, request, stale, overview) and 0155's (apply) bodies and drops the two tables and functions.
"""

import functools
import importlib.util
import pathlib
import re

from alembic import op

revision = "0156"
down_revision = "0155"
branch_labels = None
depends_on = None


@functools.cache  # each earlier migration once: some are slow to load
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


def _newest(attr: str):
    """`attr` of the newest earlier migration that defines it, whatever the chain (0099's rule)."""
    pattern = re.compile(rf"^{attr} = ", re.M)
    for path in sorted(_HERE.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] >= revision or not pattern.search(path.read_text(encoding="utf-8")):
            continue
        return getattr(_load(path), attr)
    raise RuntimeError(f"no earlier {attr}")


_SYNC = _load(_HERE / "0099_settlement_sync.py")
_EVIDENCE = _load(_HERE / "0155_ledger_settlement_evidence_reads.py")
_HISTORY = _load(_HERE / "0114_admin_account_history.py")
_ROLES = _load(_HERE.parent / "runtime_roles.py")
POLICY_NOW = _load(_HERE / "0090_ledger_payout_batches.py").POLICY_NOW
EVERYONE = _ROLES.everyone()
ROLES_SQL = ", ".join(f"'{r}'" for r in (*_ROLES.ALL_RUNTIME, "public"))
SP = "SET search_path = pg_catalog, pg_temp"
SEC = f"SECURITY DEFINER {SP}"
SETTLE = _SYNC.SETTLE
ACTION = "ledger.settlement.sync.switch"
OLD_ACTIONS = tuple(_newest("ACTIONS"))
ACTIONS = OLD_ACTIONS + (ACTION,)  # app.stepup.canonical.ACTIONS
SWITCHES, CONFIG = "ledger_settlement_sync_switches", "ledger_settlement_sync_config_reports"
TABLES = (SWITCHES, CONFIG)
RUNS = _SYNC.RUNS
SWITCH_SET = "public.ledger_settlement_sync_switch_set(text, boolean, text)"
CONFIG_REPORT = "public.ledger_settlement_sync_config_report(text, boolean)"
PROVIDERS = "('razorpay', 'stripe')"


def _enabled(p: str) -> str:
    """The provider's switch: its newest row, false when there is none (off by default)."""
    return (f"COALESCE((SELECT s.enabled FROM public.{SWITCHES} s WHERE s.provider = {p} ORDER BY s.id DESC LIMIT 1), "
            "false)")


def _enabled_at(p: str) -> str:
    """When the provider was last switched on (null if never)."""
    return f"(SELECT s.changed_at FROM public.{SWITCHES} s WHERE s.provider = {p} AND s.enabled ORDER BY s.id DESC LIMIT 1)"


_GATE = f"""
        IF NOT {_enabled('v_provider')} THEN
            RETURN pg_catalog.jsonb_build_object('result', 'disabled');  -- the switch is off: nothing is written
        END IF;"""

TABLES_SQL = f"""
    CREATE TABLE public.{SWITCHES} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        provider text NOT NULL CHECK (provider IN {PROVIDERS}),
        enabled boolean NOT NULL,
        reason text NOT NULL CHECK (char_length(reason) BETWEEN 10 AND 500 AND reason = btrim(reason)),
        changed_by uuid NOT NULL,  -- no FK: a deleted account stays named
        grant_id uuid NOT NULL UNIQUE,
        changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
    );
    CREATE INDEX {SWITCHES}_provider_idx ON public.{SWITCHES} (provider, id DESC);
    CREATE TABLE public.{CONFIG} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        provider text NOT NULL CHECK (provider IN {PROVIDERS}),
        credentials_present boolean NOT NULL,
        reported_at timestamptz NOT NULL DEFAULT clock_timestamp()
    );
    CREATE INDEX {CONFIG}_provider_idx ON public.{CONFIG} (provider, id DESC);
"""

# directly before the first write of the switch and of the request: 0155's text
_SAME_SESSION = _EVIDENCE.same_session(
    "RETURN pg_catalog.jsonb_build_object('result', 'not_authorized');  -- the caller rolls back")
SWITCH_SET_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_sync_switch_set(p_provider text, p_enabled boolean, p_reason text)
    RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_grant uuid; v_actor uuid; v_session uuid; v_owner uuid; v_id bigint;
    BEGIN
        {_EVIDENCE.READ_COMMITTED}
        IF p_provider IS NULL OR p_provider NOT IN {PROVIDERS} OR p_enabled IS NULL OR p_reason IS NULL
           OR pg_catalog.char_length(p_reason) NOT BETWEEN 10 AND 500 OR p_reason <> pg_catalog.btrim(p_reason) THEN
            RETURN pg_catalog.jsonb_build_object('result', 'bad_request');
        END IF;
        -- the provider's sync lock (0099's start): a switch never interleaves with a run's start
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat:settlement-sync:' || p_provider, 0));
        IF {_enabled('p_provider')} = p_enabled THEN
            RETURN pg_catalog.jsonb_build_object('result', 'unchanged', 'enabled', p_enabled);  -- nothing spent
        END IF;
        -- a grant is required whatever stepup_enforcement says (0082's rule): NULL is a refusal here
        v_grant := public.stepup_authorize('{ACTION}', 'settlement-sync-switch:' || p_provider,
                                           pg_catalog.jsonb_build_object('provider', p_provider, 'enabled', p_enabled,
                                                                         'reason', p_reason),
                                           '{SWITCHES}.set');
        IF v_grant IS NULL THEN
            RETURN pg_catalog.jsonb_build_object('result', 'step_up_required');
        END IF;
        SELECT g.user_id, g.session_id INTO v_actor, v_session FROM public.stepup_grants g WHERE g.id = v_grant;
        v_owner := ({POLICY_NOW});
        IF v_owner IS NULL THEN
            RETURN pg_catalog.jsonb_build_object('result', 'owner_unset');  -- the caller rolls back
        ELSIF NOT EXISTS (SELECT 1 FROM public.users u WHERE u.id = v_owner AND u.is_active AND u.role = 'admin') THEN
            RETURN pg_catalog.jsonb_build_object('result', 'owner_inactive');
        ELSIF v_actor IS DISTINCT FROM v_owner THEN
            RETURN pg_catalog.jsonb_build_object('result', 'not_owner');
        END IF;
        {_SAME_SESSION}
        INSERT INTO public.{SWITCHES} (provider, enabled, reason, changed_by, grant_id)
        VALUES (p_provider, p_enabled, p_reason, v_actor, v_grant) RETURNING id INTO v_id;
        RETURN pg_catalog.jsonb_build_object('result', 'set', 'enabled', p_enabled, 'id', v_id);
    END $$
"""

CONFIG_REPORT_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_sync_config_report(p_provider text, p_credentials_present boolean)
    RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    BEGIN
        IF p_provider IS NULL OR p_provider NOT IN {PROVIDERS} OR p_credentials_present IS NULL THEN
            RETURN pg_catalog.jsonb_build_object('result', 'bad_request');
        END IF;
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat:settlement-sync-config:' || p_provider, 0));
        IF (SELECT c.credentials_present FROM public.{CONFIG} c WHERE c.provider = p_provider ORDER BY c.id DESC LIMIT 1)
           IS NOT DISTINCT FROM p_credentials_present THEN
            RETURN pg_catalog.jsonb_build_object('result', 'unchanged');
        END IF;
        INSERT INTO public.{CONFIG} (provider, credentials_present) VALUES (p_provider, p_credentials_present);
        RETURN pg_catalog.jsonb_build_object('result', 'recorded');
    END $$
"""

# ── the gate in the three writers the process must call ──
_START_LOCK = "PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat:settlement-sync:' || p_provider, 0));"
OLD_START = _replace_fn(_SYNC.START_SQL)
START = _once(OLD_START, _START_LOCK, _START_LOCK + _GATE.replace("v_provider", "p_provider"))
_BAD_RUN = """RETURN pg_catalog.jsonb_build_object('result', 'bad_run');
        END IF;"""
OLD_APPLY = _EVIDENCE.APPLY  # 0155's text (already CREATE OR REPLACE)
APPLY = _once(OLD_APPLY, _BAD_RUN, _BAD_RUN + _GATE)
_REPORT_CHECKED = """RETURN pg_catalog.jsonb_build_object('result', 'bad_request');
        END IF;"""
OLD_REPORT = _replace_fn(_SYNC.REPORT_SQL)
REPORT = _once(OLD_REPORT, _REPORT_CHECKED, _REPORT_CHECKED + _GATE)

_PENDING = f"""NOT EXISTS (SELECT 1 FROM public.{_SYNC.REQUESTS} q WHERE q.provider = p.provider
                                         AND NOT EXISTS (SELECT 1 FROM public.{RUNS} r WHERE r.request_id = q.id))"""
OLD_REQUEST = _replace_fn(_SYNC.REQUEST_SQL)
REQUEST = f"""
    CREATE OR REPLACE FUNCTION public.ledger_settlement_sync_request(p_provider text) RETURNS jsonb LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_grant uuid; v_actor uuid; v_session uuid; v_ids bigint[];
    BEGIN
        {_EVIDENCE.READ_COMMITTED}
        IF p_provider IS NULL OR p_provider NOT IN ('razorpay', 'stripe', 'all') THEN
            RETURN pg_catalog.jsonb_build_object('result', 'bad_request');
        END IF;
        IF NOT EXISTS (SELECT 1 FROM (VALUES ('razorpay'), ('stripe')) p (provider)
                       WHERE p_provider IN (p.provider, 'all') AND {_enabled('p.provider')}) THEN
            RETURN pg_catalog.jsonb_build_object('result', 'disabled');  -- before the step-up: nothing spent
        END IF;
        IF NOT EXISTS (SELECT 1 FROM (VALUES ('razorpay'), ('stripe')) p (provider)
                       WHERE p_provider IN (p.provider, 'all') AND {_enabled('p.provider')}
                         AND {_PENDING}) THEN
            RETURN pg_catalog.jsonb_build_object('result', 'already_requested');  -- before the step-up: nothing spent
        END IF;
        -- a grant is required whatever stepup_enforcement says (0082's rule): NULL is a refusal here
        v_grant := public.stepup_authorize('{_SYNC.ACTION}', 'settlement-sync:' || p_provider,
                                           pg_catalog.jsonb_build_object('provider', p_provider), '{_SYNC.REQUESTS}.request');
        IF v_grant IS NULL THEN
            RETURN pg_catalog.jsonb_build_object('result', 'step_up_required');
        END IF;
        SELECT g.user_id, g.session_id INTO v_actor, v_session FROM public.stepup_grants g WHERE g.id = v_grant;
        {_SAME_SESSION}
        WITH ins AS (
            INSERT INTO public.{_SYNC.REQUESTS} (provider, requested_by, grant_id)
            SELECT p.provider, v_actor, v_grant FROM (VALUES ('razorpay'), ('stripe')) p (provider)
            WHERE p_provider IN (p.provider, 'all') AND {_enabled('p.provider')}
              AND {_PENDING}
            RETURNING id)
        SELECT pg_catalog.array_agg(id ORDER BY id) INTO v_ids FROM ins;
        RETURN pg_catalog.jsonb_build_object('result', 'requested', 'request_ids', pg_catalog.to_jsonb(v_ids));
    END $$
"""

# aliases w and k, never r: r is check_stale's loop record
_WINDOW = f"""pg_catalog.make_interval(hours => GREATEST({_SYNC.STALE_HOURS}, 3 *
                         COALESCE((SELECT w.interval_hours FROM public.{RUNS} w WHERE w.provider = p.provider
                                   AND w.event = 'started' ORDER BY w.id DESC LIMIT 1), 6)))"""
_LAST_OK = f"(SELECT max(k.at) FROM public.{RUNS} k WHERE k.provider = p.provider AND k.event = 'succeeded')"
# enabled, and neither a success nor the switching-on within the window
_STALE = (f"({_enabled('p.provider')} AND GREATEST(COALESCE({_LAST_OK}, '-infinity'::timestamptz), "
          f"{_enabled_at('p.provider')}) < pg_catalog.clock_timestamp() - {_WINDOW})")

OLD_STALE = _replace_fn(_SYNC.STALE_SQL)
STALE = f"""
    CREATE OR REPLACE FUNCTION public.ledger_settlement_sync_check_stale() RETURNS integer LANGUAGE plpgsql {SEC} AS $$
    DECLARE r record; v_written integer := 0;
    BEGIN
        -- only an enabled provider can be stale: no success (or switching-on) within max(24 h, 3 x its interval)
        FOR r IN
            SELECT p.provider, {_LAST_OK} AS ok_at, {_enabled_at('p.provider')} AS on_at
            FROM (VALUES ('razorpay'), ('stripe')) p (provider) WHERE {_STALE}
        LOOP
            IF public.ledger_settlement_sync_alert('settlement_sync_stale',
                   CASE WHEN r.ok_at IS NULL OR r.ok_at < r.on_at THEN 'never_succeeded' ELSE 'not_current' END,
                   pg_catalog.jsonb_build_object('provider', r.provider)) THEN
                v_written := v_written + 1;
            END IF;
        END LOOP;
        RETURN v_written;
    END $$
"""

OVERVIEW_SQL = f"""
    CREATE FUNCTION public.ledger_settlement_sync_overview()
    RETURNS TABLE (o_provider text, o_last_success_at timestamptz, o_watermark timestamptz, o_last_run_at timestamptz,
                   o_last_outcome text, o_last_error text, o_stale boolean, o_request_pending boolean,
                   o_discrepancies_30d bigint, o_enabled boolean, o_enabled_changed_at timestamptz,
                   o_credentials text, o_credentials_reported_at timestamptz, o_running boolean, o_failed boolean,
                   o_never_run boolean)
    LANGUAGE sql STABLE {SEC} AS $$
        SELECT p.provider,
               {_LAST_OK},
               (SELECT r.fetched_to FROM public.{RUNS} r WHERE r.provider = p.provider AND r.event = 'succeeded'
                ORDER BY r.id DESC LIMIT 1),
               (SELECT max(r.at) FROM public.{RUNS} r WHERE r.provider = p.provider AND r.event = 'started'),
               (SELECT r.event FROM public.{RUNS} r WHERE r.provider = p.provider ORDER BY r.id DESC LIMIT 1),
               (SELECT r.error_code FROM public.{RUNS} r WHERE r.provider = p.provider AND r.event = 'failed'
                ORDER BY r.id DESC LIMIT 1),
               {_STALE},
               EXISTS (SELECT 1 FROM public.{_SYNC.REQUESTS} q WHERE q.provider = p.provider
                       AND NOT EXISTS (SELECT 1 FROM public.{RUNS} r WHERE r.request_id = q.id)),
               (SELECT count(*) FROM public.{_SYNC.DISCREPANCIES} d WHERE d.provider = p.provider
                AND d.detected_at > pg_catalog.clock_timestamp() - interval '30 days'),
               {_enabled('p.provider')},
               (SELECT s.changed_at FROM public.{SWITCHES} s WHERE s.provider = p.provider ORDER BY s.id DESC LIMIT 1),
               COALESCE((SELECT CASE WHEN c.credentials_present THEN 'present' ELSE 'missing' END
                         FROM public.{CONFIG} c WHERE c.provider = p.provider ORDER BY c.id DESC LIMIT 1), 'unknown'),
               (SELECT c.reported_at FROM public.{CONFIG} c WHERE c.provider = p.provider ORDER BY c.id DESC LIMIT 1),
               COALESCE((SELECT r.event = 'started' AND r.at > pg_catalog.clock_timestamp()
                                                              - interval '{_SYNC.RETRY_MINUTES} minutes'
                         FROM public.{RUNS} r WHERE r.provider = p.provider ORDER BY r.id DESC LIMIT 1), false),
               COALESCE((SELECT r.event = 'failed' FROM public.{RUNS} r WHERE r.provider = p.provider
                         AND r.event <> 'started' ORDER BY r.id DESC LIMIT 1), false),
               NOT EXISTS (SELECT 1 FROM public.{RUNS} r WHERE r.provider = p.provider)
        FROM (VALUES ('razorpay'), ('stripe')) p (provider) ORDER BY p.provider
    $$
"""
OVERVIEW = _SYNC.OVERVIEW

# ── the administrators' history: the text before this migration, with the switch as one more source ──
def _history_before() -> tuple:
    """(text, sources, {table: columns}) as the newest earlier migration leaves them: 0114's, and what a later one adds
    under HISTORY_SOURCES, HISTORY_COLUMNS and HISTORY_SQL. The upgrade builds on this text and the downgrade puts it
    back, so no earlier source is lost whatever the order of the migrations."""
    later = [p for p in sorted(_HERE.glob("[0-9]*_*.py")) if p.name[:4] < revision
             and re.search(r"^HISTORY_SOURCES = ", p.read_text(encoding="utf-8"), re.M)]
    if not later:
        return _HISTORY.CLOSED_SQL, _HISTORY.CLOSED_SOURCES, _HISTORY.CLOSED_COLUMNS
    (one,) = later  # a second one must first say how the two are joined
    module = _load(one)
    return (module.HISTORY_SQL, (*_HISTORY.CLOSED_SOURCES, *module.HISTORY_SOURCES),
            {**_HISTORY.CLOSED_COLUMNS, **module.HISTORY_COLUMNS})


OLD_CLOSED_SQL, OLD_SOURCES, OLD_COLUMNS = _history_before()
assert all(f"FROM public.{s[0]} t" in OLD_CLOSED_SQL for s in OLD_SOURCES)
READER, CLOSED = _HISTORY.READER, _HISTORY.CLOSED
SWITCH_SOURCE = (SWITCHES, "changed_at",
                 "'settlement_sync_switch_' || t.provider || CASE WHEN t.enabled THEN '_on' ELSE '_off' END",
                 "changed_by", "operator", None, "true")
_SWITCH_ARM = _once(_HISTORY._closed(*SWITCH_SOURCE), f" FROM public.{SWITCHES} t ", f", 'passkey' FROM public.{SWITCHES} t ")
SWITCH_COLUMNS = sorted(set(re.findall(r"\bt\.(\w+)", _SWITCH_ARM)))  # exactly the columns the function reads
_HEAD, _OLD_ARMS, _TAIL = OLD_CLOSED_SQL.split("$$")
CLOSED_SQL = (_once(_HEAD, "creator_id uuid)", "creator_id uuid, proof text)") + f"""$$
        SELECT h.created_at, h.action, h.actor_user_id, h.actor_type, h.creator_id, NULL::text
        FROM ({_OLD_ARMS}) h (created_at, action, actor_user_id, actor_type, creator_id)
        UNION ALL {_SWITCH_ARM}
    $$""" + _TAIL)
CLOSED_SOURCES = (*OLD_SOURCES, SWITCH_SOURCE)
CLOSED_COLUMNS = {**OLD_COLUMNS, SWITCHES: SWITCH_COLUMNS}


def _recreate_closed(sql: str) -> None:
    """0114's way: made by the reader itself, which holds CREATE on the schema for these statements only. A new output
    column does not allow CREATE OR REPLACE; the migration is one transaction, so the function is never missing."""
    op.execute(f"GRANT CREATE ON SCHEMA public TO {READER}")
    op.execute(f"SET LOCAL ROLE {READER}")
    op.execute(f"DROP FUNCTION {CLOSED}")
    op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {CLOSED} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {CLOSED} TO hyperchat_app")
    op.execute("SET LOCAL ROLE hyperchat_owner")  # what env.py set; never RESET (that is the migrator)
    op.execute(f"REVOKE CREATE ON SCHEMA public FROM {READER}")
    # taking it back gives no error when the role still has the right another way, e.g. through PUBLIC
    op.execute(f"""
        DO $$
        BEGIN
            IF has_schema_privilege('{READER}', 'public', 'CREATE') THEN
                RAISE EXCEPTION '0156 stopped: {READER} still holds CREATE on the schema public';
            END IF;
        END $$
    """)


SETTLE_FUNCTIONS = _SYNC.SETTLE_FUNCTIONS + (CONFIG_REPORT,)
APP_ONLY = (SWITCH_SET, _SYNC.REQUEST, OVERVIEW, CLOSED)

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; t text; p text; f text; bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{ROLES_SQL}] LOOP
            FOREACH t IN ARRAY ARRAY['{SWITCHES}', '{CONFIG}'] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p) <> (g = 'hyperchat_readonly' AND p = 'SELECT') THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{", ".join(f"'{x}'" for x in APP_ONLY)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app') THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{", ".join(f"'{x}'" for x in SETTLE_FUNCTIONS)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE')
                   <> (g = '{SETTLE}' OR (g = 'hyperchat_app' AND f = '{_SYNC.STALE}')) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        -- the history's reader: four columns of the switch, nothing of the reports, and CREATE taken back
        IF (SELECT array_agg(c.relname || '.' || a.attname || ':' || x.kind ORDER BY c.relname, a.attname, x.kind)
            FROM pg_catalog.pg_class c JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0
                 CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('REFERENCES')) x (kind)
            WHERE c.oid IN ('public.{SWITCHES}'::regclass, 'public.{CONFIG}'::regclass)
              AND has_column_privilege('{READER}', c.oid, a.attnum, x.kind))
           IS DISTINCT FROM ARRAY[{", ".join(f"'{SWITCHES}.{c}:SELECT'" for c in SWITCH_COLUMNS)}]
           OR has_schema_privilege('{READER}', 'public', 'CREATE') THEN
            bad := bad || '{READER} holds other rights than its four columns'::text;
        END IF;
        -- hyperchat_settle: its six writers and nothing else (0099's rule, one function more)
        FOR f IN SELECT p.oid::regprocedure::text FROM pg_catalog.pg_proc p
                 WHERE p.pronamespace = 'public'::regnamespace AND has_function_privilege('{SETTLE}', p.oid, 'EXECUTE')
                   AND p.oid NOT IN ({", ".join(f"'{s}'::regprocedure" for s in SETTLE_FUNCTIONS)})
                   AND p.prorettype <> 'pg_catalog.trigger'::pg_catalog.regtype
                   AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend d WHERE d.classid = 'pg_catalog.pg_proc'::regclass
                                   AND d.objid = p.oid AND d.deptype = 'e')
        LOOP
            bad := bad || format('{SETTLE} may EXECUTE %s', f);
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0156 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def _action_check(actions) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({', '.join(f'{chr(39)}{a}{chr(39)}' for a in actions)}))")


def _overview_grants() -> None:
    op.execute(f"REVOKE ALL ON FUNCTION {OVERVIEW} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {OVERVIEW} TO hyperchat_app")


def upgrade() -> None:
    _action_check(ACTIONS)
    op.execute(TABLES_SQL)
    for t in TABLES:
        op.execute(f"CREATE TRIGGER {t}_append_only BEFORE UPDATE OR DELETE ON public.{t} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {t}_append_only_truncate BEFORE TRUNCATE ON public.{t} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
        # 0007's default privileges gave the runtime roles DML: revoke, then grant exactly
        op.execute(f"REVOKE ALL ON public.{t} FROM {EVERYONE}")
        op.execute(f"REVOKE ALL ON SEQUENCE public.{t}_id_seq FROM {EVERYONE}")
        op.execute(f"GRANT SELECT ON public.{t} TO hyperchat_readonly")
    for sql in (SWITCH_SET_SQL, CONFIG_REPORT_SQL, START, APPLY, REPORT, REQUEST, STALE):
        op.execute(sql)
    op.execute(f"DROP FUNCTION {OVERVIEW}")
    op.execute(OVERVIEW_SQL)
    _overview_grants()
    op.execute(f"REVOKE ALL ON FUNCTION {SWITCH_SET}, {CONFIG_REPORT} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {SWITCH_SET} TO hyperchat_app")
    op.execute(f"GRANT EXECUTE ON FUNCTION {CONFIG_REPORT} TO {SETTLE}")
    op.execute(f"REVOKE EXECUTE ON FUNCTION {_SYNC.STALE} FROM hyperchat_worker")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_SYNC.STALE} TO hyperchat_app")  # the role the worker logs in as
    op.execute(f"GRANT SELECT ({', '.join(SWITCH_COLUMNS)}) ON public.{SWITCHES} TO {READER}")
    _recreate_closed(CLOSED_SQL)
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.{SWITCHES}) OR EXISTS (SELECT 1 FROM public.{CONFIG}) THEN
                RAISE EXCEPTION 'downgrade of 0156 refused: settlement sync switch or configuration records exist';
            END IF;
            IF EXISTS (SELECT 1 FROM public.stepup_challenges WHERE action = '{ACTION}') THEN
                RAISE EXCEPTION 'downgrade of 0156 stopped: step-up challenges for the sync switch exist';
            END IF;
        END $$
    """)
    _recreate_closed(OLD_CLOSED_SQL)  # the grants are 0114's
    op.execute(f"REVOKE SELECT ({', '.join(SWITCH_COLUMNS)}) ON public.{SWITCHES} FROM {READER}")
    op.execute(f"DROP FUNCTION {OVERVIEW}")
    op.execute(_SYNC.OVERVIEW_SQL)
    _overview_grants()
    for sql in (OLD_STALE, OLD_REQUEST, OLD_REPORT, OLD_APPLY, OLD_START):
        op.execute(sql)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {_SYNC.STALE} FROM hyperchat_app")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_SYNC.STALE} TO hyperchat_worker")
    op.execute(f"DROP FUNCTION {SWITCH_SET}, {CONFIG_REPORT}")
    for t in reversed(TABLES):
        op.execute(f"DROP TABLE public.{t}")
    _action_check(OLD_ACTIONS)
