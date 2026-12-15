"""Platform reserve records: the money HyperChat itself sets aside (row 7.8, M-A8p; owner decision A8 C, 2026-12-13).

Revision ID: 0101 (assigned by the owner 2026-12-15)
Revises: 0100

RECORDS ONLY (mode 'shadow'). Nothing is paid or moved, and no creator, agency or payout figure reads these tables.
INR paise only. No role, route, screen, existing table or existing function changes.

Tables (owner-owned; append-only for every role, the owner too, through 0067's ledger_entries_append_only;
hyperchat_readonly SELECT only):
* ledger_platform_reserve_limits     the owner's limits by date: minimum and maximum balance, largest single movement.
                                     Ships EMPTY, and every movement names the limits it was checked against, so
                                     nothing can be recorded until the owner sets limits.
* ledger_platform_reserve_movements  one row per change: fund (> 0), release (< 0) or adjust (either), the balance
                                     after it, the reason, the evidence (reference and SHA-256: required, not unique,
                                     because one bank statement can support several movements) and the owner's
                                     approval. approval_ref is UNIQUE: one approval, one movement.

Functions (EXECUTE the owner only; the owner records through psql, as for 0094's bank receipts):
* ledger_platform_reserve_limits_set(min, max, max_movement, effective_from, reason) -> the row's id. effective_from
      NULL means now; a past date is refused.
* ledger_platform_reserve_record(kind, amount, reason, evidence_ref, evidence_sha256, approval_ref) -> result,
      movement, balance after it. The results, in the order they are checked:
        bad_request          a missing or malformed value
        already_recorded     this approval, with the same five other values: nothing is written
        approval_conflict    this approval, with any other value: nothing is written
        limits_unset         no limits are in force
        over_movement_limit  the movement is larger than one movement may be
        insufficient         the balance would fall below zero
        above_max            the movement adds money and the balance would exceed the maximum
        recorded             written
      The approval is checked first, so a repeat answers the same after the limits or the balance changed. A balance
      below the minimum is allowed (a reserve exists to be used) and shown by the position.
* ledger_platform_reserve_position(as_of) -> the balance, the limits in force, below_min and the totals per kind.

Both writers take one lock of their own, pg_advisory_xact_lock(1919251318, 0) ('resv'), and no other, so they cannot
deadlock with the poster or the payout batches. Times are clock_timestamp() under that lock, so their order is the
order of writing.

The downgrade refuses while any limits or movement row exists.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0101"
down_revision = "0100"
branch_labels = None
depends_on = None

_PATH = pathlib.Path(__file__).parent.parent / "runtime_roles.py"
_SPEC = importlib.util.spec_from_file_location(f"_hyperchat_runtime_roles_for_{revision}", _PATH)
_ROLES = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_ROLES)
EVERYONE = _ROLES.everyone()

LIMITS = "public.ledger_platform_reserve_limits"
MOVEMENTS = "public.ledger_platform_reserve_movements"
TABLES = (LIMITS, MOVEMENTS)
LIMITS_SET = "public.ledger_platform_reserve_limits_set(bigint, bigint, bigint, timestamp with time zone, text)"
RECORD = "public.ledger_platform_reserve_record(text, bigint, text, text, text, text)"
POSITION = "public.ledger_platform_reserve_position(timestamp with time zone)"
FUNCTIONS = (LIMITS_SET, RECORD, POSITION)
LOCK = "pg_advisory_xact_lock(1919251318, 0)"
BLANKS = r"E' \t\r\n'"
CONFIG = "SET search_path = pg_catalog, pg_temp"

TABLES_SQL = (f"""
    CREATE TABLE {LIMITS} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        min_balance_inr_paise bigint NOT NULL CHECK (min_balance_inr_paise >= 0),
        max_balance_inr_paise bigint NOT NULL,
        max_movement_inr_paise bigint NOT NULL CHECK (max_movement_inr_paise > 0),
        effective_from timestamptz NOT NULL UNIQUE,
        reason text NOT NULL CHECK (char_length(reason) BETWEEN 10 AND 500),
        recorded_by text NOT NULL DEFAULT session_user,
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        CONSTRAINT ledger_platform_reserve_limits_range CHECK (max_balance_inr_paise >= min_balance_inr_paise),
        CONSTRAINT ledger_platform_reserve_limits_not_past CHECK (effective_from >= recorded_at)
    )
""", f"""
    CREATE TABLE {MOVEMENTS} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        kind text NOT NULL CHECK (kind IN ('fund', 'release', 'adjust')),
        amount_inr_paise bigint NOT NULL CHECK (amount_inr_paise <> 0),
        balance_after_inr_paise bigint NOT NULL CHECK (balance_after_inr_paise >= 0),
        limits_id bigint NOT NULL REFERENCES {LIMITS} (id) ON DELETE RESTRICT,
        reason text NOT NULL CHECK (char_length(reason) BETWEEN 10 AND 500),
        evidence_ref text NOT NULL CHECK (char_length(evidence_ref) BETWEEN 1 AND 500),
        evidence_sha256 text NOT NULL CHECK (evidence_sha256 ~ '^[0-9a-f]{{64}}$'),  -- not unique: see above
        approval_ref text NOT NULL UNIQUE
            CHECK (char_length(approval_ref) BETWEEN 1 AND 500 AND approval_ref = btrim(approval_ref, {BLANKS})),
        mode text NOT NULL DEFAULT 'shadow' CHECK (mode = 'shadow'),
        recorded_by text NOT NULL DEFAULT session_user,
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        CONSTRAINT ledger_platform_reserve_movements_sign CHECK (
            (kind = 'fund' AND amount_inr_paise > 0) OR (kind = 'release' AND amount_inr_paise < 0) OR kind = 'adjust')
    )
""")

# A REPEATABLE READ caller would read the balance as it was before it waited for the lock.
READ_COMMITTED = """
        IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'the platform reserve is recorded in a READ COMMITTED transaction only'
                USING ERRCODE = 'invalid_transaction_state';
        END IF;"""

LIMITS_SET_SQL = f"""
    CREATE FUNCTION public.ledger_platform_reserve_limits_set(p_min_balance_inr_paise bigint,
            p_max_balance_inr_paise bigint, p_max_movement_inr_paise bigint, p_effective_from timestamptz, p_reason text)
    RETURNS bigint LANGUAGE plpgsql {CONFIG} AS $$
    DECLARE
        v_now timestamptz;
        v_id bigint;
    BEGIN{READ_COMMITTED}
        PERFORM {LOCK};
        v_now := clock_timestamp();
        INSERT INTO {LIMITS} (min_balance_inr_paise, max_balance_inr_paise, max_movement_inr_paise,
                effective_from, reason, recorded_at)
            VALUES (p_min_balance_inr_paise, p_max_balance_inr_paise, p_max_movement_inr_paise,
                    COALESCE(p_effective_from, v_now), btrim(p_reason, {BLANKS}), v_now)
            RETURNING id INTO v_id;
        RETURN v_id;
    END $$
"""

RECORD_SQL = f"""
    CREATE FUNCTION public.ledger_platform_reserve_record(p_kind text, p_amount_inr_paise bigint, p_reason text,
            p_evidence_ref text, p_evidence_sha256 text, p_approval_ref text)
    RETURNS TABLE (o_result text, o_movement_id bigint, o_balance_after_inr_paise bigint)
    LANGUAGE plpgsql {CONFIG} AS $$
    DECLARE
        v_reason text := btrim(p_reason, {BLANKS});
        v_evidence text := btrim(p_evidence_ref, {BLANKS});
        v_sha256 text := lower(p_evidence_sha256);
        v_approval text := btrim(p_approval_ref, {BLANKS});
        v_now timestamptz;
        v_after numeric;
        m record;
        l record;
    BEGIN{READ_COMMITTED}
        IF COALESCE(p_kind, '') NOT IN ('fund', 'release', 'adjust') OR COALESCE(p_amount_inr_paise, 0) = 0
           OR (p_kind = 'fund' AND p_amount_inr_paise < 0) OR (p_kind = 'release' AND p_amount_inr_paise > 0)
           OR COALESCE(char_length(v_reason), 0) NOT BETWEEN 10 AND 500
           OR COALESCE(char_length(v_evidence), 0) NOT BETWEEN 1 AND 500
           OR COALESCE(v_sha256, '') !~ '^[0-9a-f]{{64}}$'
           OR COALESCE(char_length(v_approval), 0) NOT BETWEEN 1 AND 500 THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::bigint, NULL::bigint; RETURN;
        END IF;
        PERFORM {LOCK};  -- every movement and limits change, one at a time
        v_now := clock_timestamp();
        SELECT * INTO m FROM {MOVEMENTS} x WHERE x.approval_ref = v_approval;
        IF FOUND THEN
            RETURN QUERY SELECT CASE WHEN (m.kind, m.amount_inr_paise, m.reason, m.evidence_ref, m.evidence_sha256)
                                          = (p_kind, p_amount_inr_paise, v_reason, v_evidence, v_sha256)
                                     THEN 'already_recorded' ELSE 'approval_conflict' END,
                                m.id, m.balance_after_inr_paise;
            RETURN;
        END IF;
        SELECT * INTO l FROM {LIMITS} x WHERE x.effective_from <= v_now ORDER BY x.effective_from DESC LIMIT 1;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'limits_unset'::text, NULL::bigint, NULL::bigint; RETURN;
        END IF;
        SELECT COALESCE(sum(x.amount_inr_paise), 0) + p_amount_inr_paise INTO v_after FROM {MOVEMENTS} x;
        IF abs(p_amount_inr_paise::numeric) > l.max_movement_inr_paise THEN
            RETURN QUERY SELECT 'over_movement_limit'::text, NULL::bigint, NULL::bigint; RETURN;
        ELSIF v_after < 0 THEN
            RETURN QUERY SELECT 'insufficient'::text, NULL::bigint, NULL::bigint; RETURN;
        ELSIF p_amount_inr_paise > 0 AND v_after > l.max_balance_inr_paise THEN
            RETURN QUERY SELECT 'above_max'::text, NULL::bigint, NULL::bigint; RETURN;
        END IF;
        RETURN QUERY INSERT INTO {MOVEMENTS} AS x (kind, amount_inr_paise, balance_after_inr_paise, limits_id,
                reason, evidence_ref, evidence_sha256, approval_ref, recorded_at)
            VALUES (p_kind, p_amount_inr_paise, v_after::bigint, l.id, v_reason, v_evidence, v_sha256, v_approval, v_now)
            RETURNING 'recorded'::text, x.id, x.balance_after_inr_paise;
    END $$
"""

POSITION_SQL = f"""
    CREATE FUNCTION public.ledger_platform_reserve_position(p_as_of timestamptz)
    RETURNS TABLE (o_balance_inr_paise bigint, o_below_min boolean, o_limits_id bigint, o_min_balance_inr_paise bigint,
                   o_max_balance_inr_paise bigint, o_max_movement_inr_paise bigint, o_funded_inr_paise bigint,
                   o_released_inr_paise bigint, o_adjusted_inr_paise bigint)
    LANGUAGE plpgsql STABLE {CONFIG} AS $$
    BEGIN
        IF p_as_of IS NULL THEN
            RAISE EXCEPTION 'an as_of is required' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        RETURN QUERY
            SELECT b.balance, b.balance < l.min_balance_inr_paise, l.id, l.min_balance_inr_paise,
                   l.max_balance_inr_paise, l.max_movement_inr_paise, b.funded, b.released, b.adjusted
            FROM (SELECT COALESCE(sum(m.amount_inr_paise), 0)::bigint AS balance,
                         COALESCE(sum(m.amount_inr_paise) FILTER (WHERE m.kind = 'fund'), 0)::bigint AS funded,
                         COALESCE(sum(m.amount_inr_paise) FILTER (WHERE m.kind = 'release'), 0)::bigint AS released,
                         COALESCE(sum(m.amount_inr_paise) FILTER (WHERE m.kind = 'adjust'), 0)::bigint AS adjusted
                  FROM {MOVEMENTS} m WHERE m.recorded_at <= p_as_of) b
            LEFT JOIN LATERAL (SELECT * FROM {LIMITS} x WHERE x.effective_from <= p_as_of
                               ORDER BY x.effective_from DESC LIMIT 1) l ON true;
    END $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        bad text[] := ARRAY[]::text[];
        r record;
        o text;
    BEGIN
        FOR r IN SELECT a.rolname::text AS name FROM pg_catalog.pg_roles a
                 WHERE a.rolname <> current_user AND NOT a.rolsuper AND a.rolname NOT LIKE 'pg\\_%'
                 UNION ALL SELECT 'public' LOOP
            FOREACH o IN ARRAY ARRAY['{LIMITS}', '{MOVEMENTS}'] LOOP
                IF has_table_privilege(r.name, o, 'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
                   OR has_table_privilege(r.name, o, 'SELECT') <> (r.name = 'hyperchat_readonly')
                   OR has_sequence_privilege(r.name, o || '_id_seq', 'USAGE, SELECT, UPDATE') THEN
                    bad := bad || format('%s on %s', r.name, o);
                END IF;
            END LOOP;
            FOREACH o IN ARRAY ARRAY['{LIMITS_SET}', '{RECORD}', '{POSITION}'] LOOP
                IF has_function_privilege(r.name, o, 'EXECUTE') THEN
                    bad := bad || format('%s EXECUTE %s', r.name, o);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0101 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    for sql in (*TABLES_SQL, LIMITS_SET_SQL, RECORD_SQL, POSITION_SQL):
        op.execute(sql)
    for table in TABLES:
        name = table.removeprefix("public.")
        op.execute(f"CREATE TRIGGER {name}_append_only BEFORE UPDATE OR DELETE ON {table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {name}_append_only_truncate BEFORE TRUNCATE ON {table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"REVOKE ALL ON {table} FROM {EVERYONE}")  # 0007's default privileges
        op.execute(f"REVOKE ALL ON SEQUENCE {table}_id_seq FROM {EVERYONE}")
        op.execute(f"GRANT SELECT ON {table} TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(FUNCTIONS)} FROM {EVERYONE}")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {MOVEMENTS}) OR EXISTS (SELECT 1 FROM {LIMITS}) THEN
                RAISE EXCEPTION 'downgrade of 0101 refused: platform reserve records exist (rollback of a deployed '
                                'ledger is a restore)';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {', '.join(FUNCTIONS)}")
    op.execute(f"DROP TABLE {MOVEMENTS}, {LIMITS}")
