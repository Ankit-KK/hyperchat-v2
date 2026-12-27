"""Supabase Auth password-hash import into HyperChat V2 (decision D1, phase 2). DRY RUN BY DEFAULT.

Copies bcrypt hashes from the live Supabase auth.users straight into public.users.password_hash, in memory only (no
export file, nothing logged or printed), for accounts that match on BOTH auth.users.id = legacy_supabase_user_id AND
the exact top-level email, whose source hash is a bcrypt hash the V2 verifier accepts and whose target hash is still
empty. It never matches by email alone, never creates or deletes accounts, and changes no other column: roles,
creator ownership, activation and email verification stay as they are (email_confirmed_at is only counted).
The one other write is the separate --deactivate mode: it sets is_active = false, and never true, with the same
controls, for V2 accounts whose Supabase account (same legacy id) is deleted or currently banned (NV3-3), and for the
accounts the approved D1 exclusion policy keeps on hold until their identity is resolved (NV4-3, HOLD_REASONS).

Without --apply it only reads (READ ONLY transactions on both sides) and prints aggregate counts. --apply also needs a
typed confirmation, refuses on any blocker (duplicate mappings, unsupported hash formats), re-checks every planned row
under a row lock and writes all rows in ONE transaction, each conditional on the hash still being empty; any change
since the plan rolls everything back. --apply also needs --expected-fingerprint from the reviewed dry run and the D1
source freeze (docs/operations/d1-auth-freeze/) in place. The plan (freeze check, fingerprint, hashes) comes from one
source snapshot; after the confirmation the source is locked (SHARE on auth.users), verified again under the lock, and
kept locked until the target transaction has committed, so no source row can change between the verification and the
commit. Losing the lock before the commit rolls everything back; losing it in the last instant is reported (exit 4).
The lock is released right after. A privileged operator can still change the source after that; see that folder's
README for the remaining risk and the operator controls. Each run records what it wrote in
public.d1_hash_import_ledger (migration 0017) in the same transaction, under the import_run_id it prints, so a run
can be checked and undone precisely; a COMMIT that gets no reliable answer exits 5 (outcome unknown, check the
ledger). Operator guide: database/README.md.
Run:  python -m etl.auth_hash_import
"""

import argparse
import sys
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import psycopg

# The bcrypt format the sign-in verifier accepts (cost 04-12, exact shape) lives in the backend, next to the verifier;
# load that one definition instead of keeping a copy here. Missing backend code is an ImportError: the tool won't run.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from app.auth.bcrypt_format import is_supported_bcrypt  # noqa: E402

from etl.auth_readonly_report import (  # noqa: E402
    _DIGEST,
    STATEMENT_TIMEOUT_MS,
    Refused,
    check_columns,
    check_session,
    open_readonly,
    source_params,
    target_params,
)

SOURCE_TABLE = ("auth", "users")
SOURCE_COLUMNS = {"id": {"uuid"}, "email": {"varchar", "text"}, "encrypted_password": {"varchar", "text"},
                  "email_confirmed_at": {"timestamptz"}, "deleted_at": {"timestamptz"},
                  "banned_until": {"timestamptz"}}
TARGET_TABLE = ("public", "users")
TARGET_COLUMNS = {"id": {"uuid"}, "legacy_supabase_user_id": {"uuid"}, "email": {"citext", "varchar", "text"},
                  "password_hash": {"text", "varchar"}, "role": {"text"},
                  "is_active": {"bool"}}

SOURCE_SQL = (f"SELECT id::text, {_DIGEST.format('email')}, {_DIGEST.format('lower(btrim(email))')}, "
              "nullif(encrypted_password, ''), email_confirmed_at IS NOT NULL, deleted_at IS NOT NULL, "
              "coalesce(banned_until > now(), false) FROM auth.users")
_TARGET_SELECT = (f"SELECT id::text, legacy_supabase_user_id::text, {_DIGEST.format('email::text')}, "
                  f"{_DIGEST.format('lower(btrim(email::text))')}, coalesce(password_hash, '') <> '', "
                  "role = 'admin', is_active FROM public.users")

LOCK_TIMEOUT = "5s"

# ── source freeze and fingerprint (D1 cutover safeguards) ──────────────────
# The freeze is the trigger in docs/operations/d1-auth-freeze/freeze.sql. It counts as active only if the trigger is
# enabled ('O' or 'A'), a row-level before trigger on insert, update and delete (tgtype 31) with no column list or
# WHEN, and calls
# hyperchat_ops.d1_auth_freeze_guard (plpgsql) whose body hashes to FREEZE_FUNCTION_SHA256 (pinned by a test against
# freeze.sql). A trigger name alone proves nothing.
FREEZE_TRIGGER = "hyperchat_d1_auth_freeze"
FREEZE_FUNCTION = ("hyperchat_ops", "d1_auth_freeze_guard", "plpgsql")
FREEZE_FUNCTION_SHA256 = "243e5a50f507b66ece282566ff76419e9c99963a841a09faa0b9003be0e0d760"
FREEZE_TGTYPE = 1 | 2 | 4 | 8 | 16  # row | before | insert | delete | update
FREEZE_SQL = """
    SELECT t.tgenabled::text, t.tgtype::int, t.tgattr::text, t.tgqual IS NOT NULL, pn.nspname::text, p.proname::text,
           l.lanname::text, encode(sha256(convert_to(replace(p.prosrc, chr(13), ''), 'UTF8')), 'hex')
    FROM pg_catalog.pg_trigger t
    JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid
    JOIN pg_catalog.pg_namespace pn ON pn.oid = p.pronamespace
    JOIN pg_catalog.pg_language l ON l.oid = p.prolang
    WHERE n.nspname = 'auth' AND c.relname = 'users' AND t.tgname = %s AND NOT t.tgisinternal
"""

# The fingerprint covers exactly what decides matching and eligibility: id, the exact email, the password hash (empty
# = none, as above), and the deleted / banned flags as the importer evaluates them. One row per account in id order,
# each field length-prefixed ("<chars>:<value>|", "-|" for NULL), so no two different sets serialize alike. Computed
# inside PostgreSQL, so no hash leaves the server for it; email_confirmed_at is only counted, so it is not included.
FINGERPRINT_VERSION = "hyperchat-d1-source-v1"


def _field(expr: str) -> str:
    return f"coalesce(length({expr})::text || ':' || {expr}, '-') || '|'"


FINGERPRINT_SQL = (
    "SELECT encode(sha256(convert_to(%s || E'\\n' || coalesce(string_agg("
    + " || ".join([_field("id::text"), _field("email::text"), _field("nullif(encrypted_password, '')"),
                   "CASE WHEN deleted_at IS NOT NULL THEN 'd1|' ELSE 'd0|' END",
                   "CASE WHEN coalesce(banned_until > now(), false) THEN 'b1' ELSE 'b0' END"])
    + " || E'\\n', '' ORDER BY id), ''), 'UTF8')), 'hex') FROM auth.users")

# Exclusion reasons, in the order they are tested; each target row with a legacy id gets exactly one outcome.
EXCLUSIONS = ("target_legacy_id_not_in_source", "target_email_used_by_other_source_id", "id_match_email_mismatch",
              "source_deleted", "source_banned", "target_admin_account", "target_already_has_password",
              "source_without_password", "unsupported_hash_format")
BLOCKERS = ("duplicate_source_ids", "duplicate_target_legacy_ids", "unsupported_hash_format")
# NV4-3: the exclusions whose account the D1 exclusion policy (2026-10-12) keeps ON HOLD until its identity is resolved
# (reset / Google recovery only after that): V2 has no hold but is_active, so --deactivate turns them off. Recovery is
# an admin re-activation after the resolution (D11 email correction / D13 ownership), never this tool.
HOLD_REASONS = ("target_legacy_id_not_in_source", "target_email_used_by_other_source_id", "id_match_email_mismatch")


@dataclass(frozen=True)
class Source:
    id: str
    email: str | None  # hex SHA-256 digests of the email, computed by the server
    email_norm: str | None
    password_hash: str | None = field(repr=False)  # never in a repr, traceback or log
    email_confirmed: bool
    deleted: bool
    banned: bool


@dataclass(frozen=True)
class Target:
    id: str
    legacy_id: str | None
    email: str | None
    email_norm: str | None
    has_password: bool
    # An administrator is never imported: they set their password via reset. The apply role (hyperchat_auth, migration
    # 0118) may write an administrator's row, so this tool refuses it itself: in the plan, under the row lock and in
    # the UPDATE.
    is_admin: bool = False
    is_active: bool = True


@dataclass(frozen=True)
class Deactivation:
    """An active V2 account turned off by --deactivate (`why`): its Supabase account (same legacy id) is deleted or
    currently banned (NV3-3, 'banned_or_deleted'), or it is excluded pending identity resolution (NV4-3, one of
    HOLD_REASONS: the approved D1 exclusion policy keeps such an account on hold until resolved)."""
    target_id: str
    legacy_id: str
    why: str = "banned_or_deleted"
    email: str | None = None  # the target email digest at plan time: an email correction since then refuses


@dataclass(frozen=True)
class Update:
    target_id: str
    legacy_id: str
    email: str
    password_hash: str = field(repr=False)


@dataclass
class Plan:
    counts: dict[str, int]
    updates: list[Update] = field(repr=False)
    fingerprint: str = ""  # of the source snapshot the updates were read from (read_plan)
    freeze_problem: str | None = "not checked"  # None = the freeze is active on the source
    deactivations: list[Deactivation] = field(default_factory=list)

    @property
    def blocked(self) -> list[str]:
        return [b for b in BLOCKERS if self.counts[b]]


def plan(source: list[Source], target: list[Target]) -> Plan:
    src_ids = Counter(s.id for s in source)
    by_id = {s.id: s for s in source}
    tgt_ids = Counter(t.legacy_id for t in target if t.legacy_id)
    ids_by_email: dict[str, set[str]] = {}
    for s in source:
        if s.email_norm:
            ids_by_email.setdefault(s.email_norm, set()).add(s.id)
    c = Counter({k: 0 for k in ("eligible", "eligible_email_confirmed", *EXCLUSIONS)})
    updates = []
    reasons: dict[str, str] = {}
    for t in target:
        if not t.legacy_id:
            continue
        s = by_id.get(t.legacy_id)
        if s is None:
            reason = "target_legacy_id_not_in_source"
        elif t.email_norm and ids_by_email.get(t.email_norm, set()) - {t.legacy_id}:
            reason = "target_email_used_by_other_source_id"
        elif s.email is None or s.email != t.email:  # exact top-level email; case-only differences count too
            reason = "id_match_email_mismatch"
        elif s.deleted:
            reason = "source_deleted"
        elif s.banned:
            reason = "source_banned"
        elif t.is_admin:
            reason = "target_admin_account"
        elif t.has_password:
            reason = "target_already_has_password"
        elif not s.password_hash:
            reason = "source_without_password"
        elif not is_supported_bcrypt(s.password_hash):
            reason = "unsupported_hash_format"
        else:
            reason = "eligible"
            c["eligible_email_confirmed"] += s.email_confirmed
            updates.append(Update(t.id, t.legacy_id, t.email, s.password_hash))
        c[reason] += 1
        reasons[t.id] = reason
    counts = {
        "source_accounts": len(source), "target_accounts": len(target),
        "target_with_legacy_id": sum(tgt_ids.values()),
        "target_without_legacy_id": sum(1 for t in target if not t.legacy_id),
        **dict(c),
        "source_ids_not_in_target": sum(1 for i in src_ids if i not in tgt_ids),
        "duplicate_source_ids": sum(1 for n in src_ids.values() if n > 1),
        "duplicate_target_legacy_ids": sum(1 for n in tgt_ids.values() if n > 1),
    }
    if counts["eligible"] + sum(counts[e] for e in EXCLUSIONS) != counts["target_with_legacy_id"]:
        raise Refused("internal error: the plan's counts do not add up; nothing was written")
    # NV3-3: Supabase keeps deleted / banned in auth.users only (not in the public dump), so the ETL loads those
    # accounts active. Matched by the exact legacy id (whatever the email): --deactivate turns them off, never on.
    # NV4-3: and every account excluded pending identity resolution (HOLD_REASONS), one row per account (flagged
    # first). A dry run shows each category's ACTIVE accounts; after --deactivate every one of them must be 0.
    def why(t: Target) -> str | None:
        if (s := by_id.get(t.legacy_id)) is not None and (s.deleted or s.banned):
            return "banned_or_deleted"
        return reasons[t.id] if reasons.get(t.id) in HOLD_REASONS else None

    planned = [(t, why(t)) for t in target if t.legacy_id]
    deactivations = [Deactivation(t.id, t.legacy_id, w, t.email) for t, w in planned if w and t.is_active]
    counts["deactivate_banned_or_deleted"] = sum(1 for x in deactivations if x.why == "banned_or_deleted")
    for r in HOLD_REASONS:
        counts[f"hold_{r}"] = sum(1 for x in deactivations if x.why == r)
    counts["banned_or_deleted_already_inactive"] = sum(1 for t, w in planned if w == "banned_or_deleted"
                                                       and not t.is_active)
    counts["hold_already_inactive"] = sum(1 for t, w in planned if w in HOLD_REASONS and not t.is_active)
    return Plan(counts, updates, deactivations=deactivations)


def read_sources(conn: psycopg.Connection) -> list[Source]:
    conn.execute(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}")
    return [Source(*row) for row in conn.execute(SOURCE_SQL).fetchall()]


def read_targets(conn: psycopg.Connection) -> list[Target]:
    conn.execute(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}")
    return [Target(*row) for row in conn.execute(_TARGET_SELECT).fetchall()]


def check_writer(conn: psycopg.Connection) -> None:
    """The apply role: the expected columns, UPDATE on password_hash, insert on the import ledger, not a superuser."""
    check_columns(conn, TARGET_TABLE, TARGET_COLUMNS, "target")
    ok = conn.execute("SELECT NOT r.rolsuper AND has_column_privilege('public.users', 'password_hash', 'UPDATE') "
                      "FROM pg_roles r WHERE r.rolname = current_user").fetchone()[0]
    if not ok:
        raise Refused("target: the role needs UPDATE on public.users.password_hash and must not be a superuser")
    ledger = conn.execute("SELECT CASE WHEN to_regclass('public.d1_hash_import_ledger') IS NULL THEN false "
                          "ELSE has_table_privilege('public.d1_hash_import_ledger', 'INSERT') END").fetchone()[0]
    if not ledger:
        raise Refused("target: public.d1_hash_import_ledger (migration 0017) is missing or the role may not insert "
                      "into it; without it a run cannot be verified or undone; nothing was written")


# One row per imported account, in the same transaction as the hashes (migration 0017): the run's rows exist if and only
# if its hashes were committed, and hash_sha256 lets a rollback touch only hashes that are still exactly what it wrote.
_LEDGER_ROWS = ("INSERT INTO public.d1_hash_import_ledger (run_id, user_id, hash_sha256, source_fingerprint) "
                f"SELECT %s, id, {_DIGEST.format('password_hash')}, %s FROM public.users WHERE id = ANY(%s::uuid[])")


class CommitOutcomeUnknown(Exception):
    """The target COMMIT was sent but no reliable answer came back (connection lost, interrupted): the run may or may
    not have committed. Only the ledger rows for `run_id` can tell (docs/operations/d1-auth-freeze/import_status.sql)."""

    def __init__(self, run_id: str):
        super().__init__(run_id)
        self.run_id = run_id


def _rollback_confirmed(conn: psycopg.Connection, exc: BaseException) -> bool:
    """A COMMIT the server answered with an error, on a connection that is still intact, was rolled back. Anything
    else during COMMIT (no SQLSTATE, a closed or broken connection, an interrupt) leaves the outcome unknown."""
    return isinstance(exc, psycopg.Error) and exc.sqlstate is not None and not conn.closed and not conn.broken


def _write(cur: psycopg.Cursor, u: Update) -> int:
    cur.execute(f"UPDATE public.users SET password_hash = %s WHERE id = %s AND legacy_supabase_user_id = %s "
                f"AND {_DIGEST.format('email::text')} = %s AND coalesce(password_hash, '') = '' "
                "AND role <> 'admin'",
                (u.password_hash, u.target_id, u.legacy_id, u.email))
    return cur.rowcount


def apply(conn: psycopg.Connection, p: Plan, before_commit=None, run_id: str | None = None) -> int:
    """All planned rows in ONE transaction: lock them (users rows, the app's first lock), re-check that each is still
    exactly as planned, then write each conditionally, plus one import-ledger row each under `run_id`. Any difference
    raises and rolls back every row. `before_commit` runs last inside that transaction (main() checks the source lock
    there); if it raises, nothing is committed. If the COMMIT itself fails without a reliable answer, raises
    CommitOutcomeUnknown: the run may have committed."""
    if p.blocked:
        raise Refused(f"blocked by {', '.join(p.blocked)}; nothing was written")
    if len(p.fingerprint) != 64 or not all(ch in "0123456789abcdef" for ch in p.fingerprint):
        raise Refused("the plan has no source fingerprint (read it with read_plan); nothing was written")
    run_id = run_id or str(uuid.uuid4())
    committing = False
    try:
        with conn.transaction(), conn.cursor() as cur:
            _write_all(conn, cur, p, run_id)
            if before_commit:
                before_commit()
            committing = True  # leaving this block sends COMMIT
    except BaseException as exc:
        if committing and not _rollback_confirmed(conn, exc):
            raise CommitOutcomeUnknown(run_id) from exc
        raise
    return len(p.updates)


def _write_all(conn: psycopg.Connection, cur: psycopg.Cursor, p: Plan, run_id: str) -> None:
    """Every write of one apply() run: lock and re-check the planned rows, write them, record them in the ledger."""
    cur.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    cur.execute(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}")
    check_writer(conn)
    ids = [u.target_id for u in p.updates]
    cur.execute(f"{_TARGET_SELECT} WHERE id = ANY(%s::uuid[]) ORDER BY id FOR UPDATE", (ids,))
    now = {row[0]: Target(*row) for row in cur.fetchall()}
    for u in p.updates:
        t = now.get(u.target_id)
        if t is None or (t.legacy_id, t.email, t.has_password, t.is_admin) != (u.legacy_id, u.email, False, False):
            raise Refused("target changed since the plan; nothing was written")
    for u in p.updates:
        if _write(cur, u) != 1:
            raise Refused("target changed while writing; nothing was written")
    cur.execute(_LEDGER_ROWS, (run_id, p.fingerprint, ids))
    if cur.rowcount != len(p.updates):
        raise Refused("the import ledger could not record every row; nothing was written")


def render(counts: dict[str, int], title: str) -> str:
    if not all(type(v) is int for v in counts.values()):  # a real check, not assert: `python -O` drops asserts
        raise ValueError("the summary holds counts only")
    width = max(map(len, counts))
    return "\n".join([title] + [f"  {k.ljust(width)}  {v}" for k, v in counts.items()])


def connect_source(params: dict) -> psycopg.Connection:
    conn = open_readonly(application_name="hyperchat-auth-hash-import", **params)
    if not conn.pgconn.ssl_in_use:
        conn.close()
        raise Refused("source: the connection is not using TLS")
    return conn


def freeze_problem(conn: psycopg.Connection) -> str | None:
    """None when the freeze trigger is in place exactly as reviewed; otherwise why not (safe to print)."""
    rows = conn.execute(FREEZE_SQL, (FREEZE_TRIGGER,)).fetchall()
    if not rows:
        return f"the trigger {FREEZE_TRIGGER} is missing on auth.users (run freeze.sql)"
    enabled, tgtype, columns, has_when, schema, name, language, body_sha256 = rows[0]
    if enabled not in ("O", "A"):
        return f"the trigger {FREEZE_TRIGGER} is not enabled (tgenabled={enabled!r}; 'D' disabled, 'R' replica only)"
    if tgtype != FREEZE_TGTYPE or columns.strip() or has_when:
        return (f"the trigger {FREEZE_TRIGGER} is malformed: it must fire before every insert, update and delete, for "
                "each row, without a column list or WHEN condition")
    if (schema, name, language) != FREEZE_FUNCTION:
        return f"the trigger {FREEZE_TRIGGER} calls {schema}.{name} ({language}), not hyperchat_ops.d1_auth_freeze_guard"
    if body_sha256 != FREEZE_FUNCTION_SHA256:
        return "the freeze function's body differs from the reviewed freeze.sql"
    return None


def source_fingerprint(conn: psycopg.Connection) -> str:
    return conn.execute(FINGERPRINT_SQL, (FINGERPRINT_VERSION,)).fetchone()[0]


def read_plan(src: psycopg.Connection, tgt: psycopg.Connection, accept_writable_source_role: bool) -> Plan:
    """The freeze check, the fingerprint and the hashes come from ONE source transaction (REPEATABLE READ, see
    open_readonly): the fingerprint describes exactly the rows this plan would import. That snapshot cannot see changes
    committed after it began, so --apply verifies the source again under a lock that it holds through the target
    commit (apply_under_source_lock)."""
    try:
        check_session(src, SOURCE_TABLE, SOURCE_COLUMNS, "source", accept_writable_source_role)
        problem = freeze_problem(src)
        fingerprint = source_fingerprint(src)
        sources = read_sources(src)
    finally:
        src.rollback()
    try:
        check_columns(tgt, TARGET_TABLE, TARGET_COLUMNS, "target")
        p = plan(sources, read_targets(tgt))
    finally:
        tgt.rollback()
    p.fingerprint, p.freeze_problem = fingerprint, problem
    return p


# ── the source lock around the target commit ───────────────────────────────
# After the operator confirms, a fresh source transaction takes SHARE on auth.users. SHARE conflicts with every insert,
# update, delete and truncate on the table (also with session_replication_role = replica) and with enabling, disabling,
# dropping or replacing its triggers, but not with reads: until it is released no source row can change. It is
# released only after the target transaction has committed or rolled back. It does NOT stop a superuser from replacing
# the trigger's function or editing pg_trigger directly; those cannot change data while the lock is held, only weaken
# the freeze for later. Waiting for in-flight writes is bounded (SOURCE_LOCK_TIMEOUT). If the importer stalls while
# holding it, the server ends the session (SOURCE_LOCK_IDLE_LIMIT), which frees the lock: the import then rolls back,
# or, in the last instant, reports it (exit 4). The source role needs MAINTAIN on auth.users (PostgreSQL 17+) or table
# update / delete / truncate (earlier versions, with --accept-writable-source-role); the transaction stays READ ONLY.
SOURCE_LOCK_TIMEOUT = "5s"
SOURCE_LOCK_IDLE_LIMIT = "20s"
_LOCK_HELD_SQL = ("SELECT count(*) FROM pg_catalog.pg_locks WHERE pid = pg_backend_pid() AND locktype = 'relation' "
                  "AND relation = 'auth.users'::regclass AND mode = 'ShareLock' AND granted")


def lock_source(src: psycopg.Connection, expected_fingerprint: str, p: Plan) -> None:
    """Take SHARE on auth.users in a FRESH source transaction, then verify under it: the freeze is exactly the reviewed
    one, the fingerprint equals the reviewed value, and every planned hash is still the source's current hash for an
    eligible account. The snapshot is taken after the lock, so it is the current state, and it cannot change while the
    lock is held. Leaves the transaction (and the lock) open on success; callers must release_source() in every case.
    Raises Refused (or a database error) before anything is written to the target."""
    src.execute(f"SET LOCAL lock_timeout = '{SOURCE_LOCK_TIMEOUT}'; "
                f"SET LOCAL idle_in_transaction_session_timeout = '{SOURCE_LOCK_IDLE_LIMIT}'; "
                f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}; "
                "SET LOCAL row_security = off")  # row-level security raises instead of hiding rows (check_row_security)
    try:
        src.execute("LOCK TABLE auth.users IN SHARE MODE")
    except psycopg.errors.LockNotAvailable:
        raise Refused(f"could not lock the source within {SOURCE_LOCK_TIMEOUT} (writes to auth.users in progress); "
                      "nothing was written; try again") from None
    except psycopg.errors.InsufficientPrivilege:
        raise Refused("the source role may not lock auth.users: it needs MAINTAIN on it (PostgreSQL 17+) or table "
                      "update, delete or truncate (earlier versions, with --accept-writable-source-role); nothing was "
                      "written") from None
    problem = freeze_problem(src)
    if problem:
        raise Refused(f"the source freeze is not active under the lock: {problem}; nothing was written")
    if source_fingerprint(src) != expected_fingerprint:
        raise Refused("the source changed after the plan was read (under the lock it no longer matches the reviewed "
                      "fingerprint); nothing was written")
    current = {s.id: s for s in read_sources(src)}
    for u in p.updates:
        s = current.get(u.legacy_id)
        if s is None or s.email != u.email or s.deleted or s.banned or s.password_hash != u.password_hash:
            raise Refused("a planned hash no longer matches the locked source; nothing was written")
    for x in p.deactivations:  # (a hold's cause, the source ids and emails, is covered by the fingerprint above)
        s = current.get(x.legacy_id)
        if x.why == "banned_or_deleted" and (s is None or not (s.deleted or s.banned)):
            raise Refused("a planned deactivation no longer matches the locked source; nothing was written")


def source_lock_held(src: psycopg.Connection) -> bool:
    """True only if this session's transaction is alive and still holds the SHARE lock. Locks are kept until the
    transaction ends, and any error in it ends them at once, so True also proves the lock was held continuously since
    lock_source; any failure (the session ended, the query failed) means it may not have been."""
    try:
        return src.execute(_LOCK_HELD_SQL).fetchone()[0] == 1
    except psycopg.Error:
        return False


def require_source_lock(src: psycopg.Connection) -> None:
    """Run inside the target transaction just before its COMMIT."""
    if not source_lock_held(src):
        raise Refused("the source lock was lost before the target commit (the source session ended or failed); "
                      "nothing was written")


def release_source(src: psycopg.Connection) -> None:
    try:
        src.rollback()
    except psycopg.Error:
        src.close()  # the session is already gone, and its lock with it; never reuse the connection


def apply_under_source_lock(src: psycopg.Connection, tgt: psycopg.Connection, p: Plan,
                            expected_fingerprint: str, run_id: str | None = None) -> tuple[int, bool]:
    """Lock and verify the source, write the target in one transaction and commit it while the source lock is still
    held, then release the lock. Returns (rows updated, lock proven held through the target commit). Nothing is
    written if locking or verification fails or the lock is lost before the commit."""
    try:
        lock_source(src, expected_fingerprint, p)
        updated = apply(tgt, p, before_commit=lambda: require_source_lock(src), run_id=run_id)
        return updated, source_lock_held(src)
    finally:
        release_source(src)


def deactivate(conn: psycopg.Connection, p: Plan, before_commit=None) -> int:
    """NV3-3: set is_active = false for every planned account in ONE transaction, each row locked and re-checked
    (same legacy id, still active), each write conditional on is_active; never sets it true. Runs as the migration
    role (hyperchat_migrator, SET ROLE hyperchat_owner): an administrator row is refused to every runtime role (0024)
    and a runtime-role is_active change needs a step-up grant (0027). Same commit handling as apply()."""
    duplicates = [b for b in ("duplicate_source_ids", "duplicate_target_legacy_ids") if p.counts.get(b)]
    if duplicates:  # an ambiguous legacy id never decides which account is turned off
        raise Refused(f"blocked by {', '.join(duplicates)}; nothing was written")
    if len(p.fingerprint) != 64 or not all(ch in "0123456789abcdef" for ch in p.fingerprint):
        raise Refused("the plan has no source fingerprint (read it with read_plan); nothing was written")
    committing = False
    try:
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
            cur.execute(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}")
            cur.execute("SET LOCAL ROLE hyperchat_owner")
            ids = [x.target_id for x in p.deactivations]
            cur.execute(f"{_TARGET_SELECT} WHERE id = ANY(%s::uuid[]) ORDER BY id FOR UPDATE", (ids,))
            now = {row[0]: Target(*row) for row in cur.fetchall()}
            for x in p.deactivations:
                t = now.get(x.target_id)
                if t is None or (t.legacy_id, t.is_active) != (x.legacy_id, True) or (
                        x.email is not None and t.email != x.email):
                    raise Refused("target changed since the plan; nothing was written")
            for x in p.deactivations:
                cur.execute("UPDATE public.users SET is_active = false WHERE id = %s AND legacy_supabase_user_id = %s "
                            "AND is_active", (x.target_id, x.legacy_id))
                if cur.rowcount != 1:
                    raise Refused("target changed while writing; nothing was written")
            if before_commit:
                before_commit()
            committing = True
    except BaseException as exc:
        if committing and not _rollback_confirmed(conn, exc):
            raise CommitOutcomeUnknown("deactivate") from exc
        raise
    return len(p.deactivations)


def deactivate_under_source_lock(src: psycopg.Connection, tgt: psycopg.Connection, p: Plan,
                                 expected_fingerprint: str) -> tuple[int, bool]:
    """deactivate() while the source is locked and verified, as apply_under_source_lock does for hashes."""
    try:
        lock_source(src, expected_fingerprint, p)
        n = deactivate(tgt, p, before_commit=lambda: require_source_lock(src))
        return n, source_lock_held(src)
    finally:
        release_source(src)


def check_apply_guard(p: Plan, expected_fingerprint: str | None) -> None:
    """--apply only for the exact source set that was reviewed, and only while the freeze holds it still."""
    if not expected_fingerprint:
        raise Refused("--apply needs --expected-fingerprint (the source_fingerprint of the reviewed dry run)")
    if p.freeze_problem:
        raise Refused(f"the source freeze is not active: {p.freeze_problem}; nothing was written")
    if p.fingerprint != expected_fingerprint:
        raise Refused("the source fingerprint differs from the reviewed dry run: the source changed since it was "
                      "reviewed; run the report and the dry run again; nothing was written")


def _fingerprint_arg(value: str) -> str:
    value = value.strip().lower()
    if len(value) != 64 or not all(ch in "0123456789abcdef" for ch in value):
        raise argparse.ArgumentTypeError("a SHA-256 hex digest (64 hex characters) is required")
    return value


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m etl.auth_hash_import",
        description="Import Supabase bcrypt password hashes into HyperChat V2 for accounts matching on legacy id AND "
                    "email. DRY RUN unless --apply. Connection details are prompted for.")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="write the hashes (after a typed confirmation)")
    mode.add_argument("--deactivate", action="store_true",
                      help="deactivate the V2 accounts whose Supabase account is deleted or banned (NV3-3) and those "
                           "excluded pending identity resolution (NV4-3: legacy id missing in Supabase, email held by "
                           "another Supabase id, email mismatch); migration role, typed confirmation; never "
                           "re-activates")
    ap.add_argument("--allow-dev-target", action="store_true",
                    help="permit --apply into hyperchat_dev (real hashes stay out of DEV without separate approval)")
    ap.add_argument("--accept-writable-source-role", action="store_true",
                    help="allow a source role that has write privileges (the source transaction is still READ ONLY)")
    ap.add_argument("--expected-fingerprint", type=_fingerprint_arg, metavar="SHA256",
                    help="with --apply: the source_fingerprint printed by the reviewed dry run (required)")
    args = ap.parse_args(argv)
    write = args.apply or args.deactivate
    print("APPLY: hashes will be written after confirmation." if args.apply
          else "DEACTIVATE: banned / deleted and held (excluded, unresolved) accounts will be deactivated after "
          "confirmation." if args.deactivate
          else "DRY RUN: nothing will be written.", file=sys.stderr)
    p = None
    try:
        if write and not args.expected_fingerprint:
            raise Refused("--apply / --deactivate need --expected-fingerprint (the reviewed dry run's "
                          "source_fingerprint)")
        source = source_params()
        # hyperchat_auth: since migration 0118 no other runtime role sees whether an account has a password
        target = target_params(role="hyperchat_migrator" if args.deactivate else "hyperchat_auth",
                               dbname=None if write else "hyperchat_dev")
        if write and target["dbname"] == "hyperchat_dev" and not args.allow_dev_target:
            raise Refused("--apply / --deactivate into hyperchat_dev need --allow-dev-target (and the owner's "
                          "explicit approval)")
        with connect_source(source) as src:
            with psycopg.connect(**target, application_name="hyperchat-auth-hash-import", connect_timeout=15) as tgt:
                tgt.read_only = not write
                if args.deactivate:  # the migrator (NOINHERIT) reads and writes users only as the owner
                    tgt.execute("SET ROLE hyperchat_owner")
                    tgt.commit()  # session-level: the plan's rollbacks keep it
                p = read_plan(src, tgt, args.accept_writable_source_role)
                print(render(p.counts, "PLAN (aggregate counts only)"))
                print(f"source_fingerprint  {p.fingerprint}")
                print("source_freeze       " + ("active" if p.freeze_problem is None
                                                else f"NOT ACTIVE: {p.freeze_problem}"))
                if not write:
                    print("dry run: nothing was written", file=sys.stderr)
                    return 0
                if args.deactivate:
                    check_apply_guard(p, args.expected_fingerprint)
                    if not p.deactivations:
                        print("nothing to deactivate", file=sys.stderr)
                        return 0
                    phrase = f"DEACTIVATE {len(p.deactivations)} ACCOUNTS IN {target['dbname']}"
                    if input(f'Type exactly "{phrase}" to write, anything else cancels: ').strip() != phrase:
                        print("cancelled: nothing was written", file=sys.stderr)
                        return 3
                    n, lock_held = deactivate_under_source_lock(src, tgt, p, args.expected_fingerprint)
                    print(render({"deactivated": n}, "DEACTIVATED (one transaction, committed)"))
                    if not lock_held:
                        print("ALERT: the deactivation committed, but the source lock could not be shown to have "
                              "been held through the commit; run a fresh dry run and compare source_fingerprint "
                              "with the reviewed value before continuing.", file=sys.stderr)
                        return 4
                    return 0
                if p.blocked:
                    raise Refused(f"blocked by {', '.join(p.blocked)}; nothing was written")
                check_apply_guard(p, args.expected_fingerprint)
                if not p.updates:
                    print("nothing to import", file=sys.stderr)
                    return 0
                phrase = f"IMPORT {len(p.updates)} HASHES INTO {target['dbname']}"
                if input(f'Type exactly "{phrase}" to write, anything else cancels: ').strip() != phrase:
                    print("cancelled: nothing was written", file=sys.stderr)
                    return 3
                run_id = str(uuid.uuid4())
                print(f"import_run_id       {run_id}", flush=True)  # before writing: the ledger key for this run
                updated, lock_held = apply_under_source_lock(src, tgt, p, args.expected_fingerprint, run_id)
                print(render({"updated": updated}, "APPLIED (one transaction, committed)"))
                if not lock_held:  # detection only: the commit has already happened
                    print(f"ALERT: import run {run_id} committed, but the source lock could not be shown to have been "
                          "held through the commit (the source session ended at the last moment), so the source may "
                          "have changed. Keep V2 sign-in off and legacy frozen. Run a fresh dry run now: if "
                          "source_fingerprint equals the reviewed value and the freeze is active, the import matches "
                          "the source; otherwise roll back THIS run with rollback_import.sql and follow the exit-4 "
                          "steps in docs/operations/d1-auth-freeze/README.md. Do not re-run --apply first.",
                          file=sys.stderr)
                    return 4
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except CommitOutcomeUnknown as exc:  # never claim either outcome: the ledger decides
        print(f"failed: the COMMIT of import run {exc.run_id} got no reliable answer ({type(exc.__cause__).__name__}); "
              "the import MAY HAVE COMMITTED. Do not retry --apply and do not unfreeze legacy. Keep V2 sign-in off and "
              "check the run with docs/operations/d1-auth-freeze/import_status.sql (run_id above): imported = the "
              "planned count means it committed, 0 means it rolled back; then follow the README. If the target "
              "cannot be checked, stop and escalate.", file=sys.stderr)
        return 5
    except psycopg.Error as exc:  # messages may name hosts or roles: print only the class and SQLSTATE
        print(f"failed: {type(exc).__name__} (SQLSTATE {exc.sqlstate or 'n/a'}); nothing was written by this run "
              "unless APPLIED was printed", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("cancelled", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - never let a traceback print values
        print(f"failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        p = None  # drop the in-memory hashes
    return 0


if __name__ == "__main__":
    sys.exit(main())
