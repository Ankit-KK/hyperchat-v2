#!/usr/bin/env bash
# Audit N7: run deploy/postgres/narrow_database_acl.sh for real against a THROWAWAY PostgreSQL 15 cluster built like
# DEV's 15/restoretest (port 5433, roles.sql, the legacy login role "hyperchat" with its own CONNECT on
# hyperchat_restore_test, default PUBLIC grants), and check each step with check_isolation.sh's own query.
# Only in a disposable container, as root, with the Debian/PGDG postgresql-15 packages and sudo installed:
#     HYPERCHAT_THROWAWAY_CONTAINER=1 bash tests/e2e/narrow_database_acl_check.sh
# It refuses to run when a cluster already exists on 5433 (never a real server).
set -euo pipefail
[ "${HYPERCHAT_THROWAWAY_CONTAINER:-}" = 1 ] || { echo "refusing: throwaway containers only" >&2; exit 2; }
[ "$(id -u)" = 0 ] || { echo "refusing: needs root (as on the server)" >&2; exit 2; }
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SCRIPT="$ROOT/deploy/postgres/narrow_database_acl.sh"; DB=hyperchat_restore_test
! pg_lsclusters -h 2>/dev/null | awk '{print $3}' | grep -qx 5433 || { echo "refusing: a cluster exists on 5433" >&2; exit 2; }
pg_createcluster 15 restoretest -p 5433 --start >/dev/null
trap 'pg_dropcluster 15 restoretest --stop >/dev/null 2>&1 || true' EXIT
psql_() { (cd / && sudo -u postgres psql -X -q -At -v ON_ERROR_STOP=1 -h /var/run/postgresql -p 5433 -d postgres "$@"); }
psql_ -f "$ROOT/deploy/postgres/roles.sql" >/dev/null 2>&1
psql_ -c "CREATE ROLE hyperchat LOGIN" -c "CREATE DATABASE $DB" -c "GRANT CONNECT ON DATABASE $DB TO hyperchat"
# check_isolation.sh's foreign_db_reach rule, for this database
iso() { psql_ -c "SELECT coalesce(string_agg(r.rolname, ' ' ORDER BY r.rolname), '') FROM pg_roles r
                  WHERE r.rolcanlogin AND NOT r.rolsuper AND r.rolname <> 'hyperchat_migrator'
                    AND has_database_privilege(r.rolname, '$DB', 'CONNECT')"; }
acl() { psql_ -c "SELECT coalesce(datacl::text, 'default') FROM pg_database WHERE datname = '$DB'"; }
fail=0; expect() { if [ "$2" = "$3" ]; then echo "ok    $1"; else echo "FAIL  $1: got '$2', want '$3'"; fail=1; fi; }

expect "before: every login role reaches $DB" "$(iso | wc -w)" 10   # 9 runtime roles + hyperchat
"$SCRIPT" 5433 "$DB" | grep -q "R0 done" && echo "ok    R0 read-only"
before="$(acl)"
if "$SCRIPT" 5433 "$DB" --apply-r2b >/dev/null 2>&1; then echo "FAIL  R2b committed before R2"; fail=1; fi
expect "R2b before R2 rolls back (ACL unchanged)" "$(acl)" "$before"
"$SCRIPT" 5433 "$DB" --apply-r2 >/dev/null
expect "after R2: only the legacy role reaches $DB (the N7 finding)" "$(iso)" hyperchat
expect "after R2: hyperchat_payrecovery is checked and cannot connect" \
    "$(psql_ -c "SELECT has_database_privilege('hyperchat_payrecovery', '$DB', 'CONNECT')")" f
"$SCRIPT" 5433 "$DB" --apply-r2b | grep -q "login reach: ''" && echo "ok    R2b reports no login reach"
expect "after R2b: no non-superuser login role reaches $DB (check_isolation passes)" "$(iso)" ""
expect "after R2b: role hyperchat keeps LOGIN" "$(psql_ -c "SELECT rolcanlogin FROM pg_roles WHERE rolname = 'hyperchat'")" t
expect "after R2b: postgres keeps CONNECT (the ETL source runs as postgres, read-only)" \
    "$(psql_ -c "SELECT has_database_privilege('postgres', '$DB', 'CONNECT')")" t
psql_ -c "GRANT CONNECT ON DATABASE $DB TO hyperchat"  # the printed undo
expect "undo restores the R2 state" "$(iso)" hyperchat
[ "$fail" = 0 ] && echo "narrow_database_acl check: PASS" || { echo "narrow_database_acl check: FAIL"; exit 1; }
