#!/usr/bin/env bash
# Phase 2B reference run (PostgreSQL 17): one disposable machine, fresh clusters, nothing but the repository.
# The SAME script runs on both venues (GitHub-hosted runner = venue A; the disposable OCI VM = venue C, see
# docs/operations/phase2b-i10-oci-second-venue.md). It needs the pinned PostgreSQL 17 binaries already installed
# (.github/scripts/pgdg-install.sh 17 <exact version>), python with backend/requirements-dev.txt, and NO credentials:
# every cluster is created here, trust-authenticated on 127.0.0.1 only, and thrown away with the machine.
#
#   PHASE2B_PG_VERSION=17.12 PHASE2B_WORK=/tmp/phase2b bash database/phase2b/reference_run.sh
#
# Steps (each fails the run):
#   1  the server binary is exactly PHASE2B_PG_VERSION
#   2  E17: initdb (UTF8, C.UTF-8, data checksums: setup_cluster.sh's pg_createcluster options) on 127.0.0.1:55447
#   3  bootstrap as documented: deploy/postgres/roles.sql, then setup_cluster.sh's own CREATE DATABASE / REVOKE /
#      GRANT CONNECT statements (read from that file, not retyped)
#   4  alembic upgrade to every registered head 0034..head in turn, as hyperchat_migrator; at each head a read-only
#      capture (capture_i10.py) and a real verifier run as hyperchat_readonly
#   5  compare_i10.py: every head, key by key, against the COMMITTED source derivation (derive_i10.py --check first);
#      manifest.py: the captures must reproduce the committed venue-A manifest (evidence/venue-a-github-pg17)
#   6  the I10 activation tests (test_verify_db.py test_i10_act_* and test_rev7_c0_db) on E17 in Phase 2B mode, and
#      the migrator-edge (A2 / I9) tests on the exclusive X17 cluster (127.0.0.1:55457)
#   7  environment record, SHA256SUMS over every artefact; clusters stopped and their data removed
set -euo pipefail

: "${PHASE2B_PG_VERSION:?the exact PostgreSQL version, e.g. 17.12}"
: "${PHASE2B_WORK:?a new, empty work directory}"
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
BIN=${PHASE2B_PGBIN:-/usr/lib/postgresql/17/bin}
PY=${PYTHON:-python3}
E17=55447 X17=55457 DB=hyperchat_phase2b HOST=127.0.0.1
OUT="$PHASE2B_WORK/artefacts"
export PATH="$BIN:$PATH"  # psql / pg_dump of the pinned build first (setup-test-db.sh uses psql)

[ ! -e "$PHASE2B_WORK" ] || [ -z "$(ls -A "$PHASE2B_WORK")" ] || { echo "refusing: $PHASE2B_WORK is not empty" >&2; exit 2; }
mkdir -p "$OUT/captures" "$PHASE2B_WORK/quarantine"
log() { echo "== phase2b: $*"; }

# 1 ── the pinned server
got=$("$BIN/postgres" --version)
case "$got" in "postgres (PostgreSQL) $PHASE2B_PG_VERSION "* | "postgres (PostgreSQL) $PHASE2B_PG_VERSION") ;;
  *) echo "refusing: $got is not PostgreSQL $PHASE2B_PG_VERSION" >&2; exit 2 ;; esac
log "server binary: $got"

# 2 ── fresh clusters, loopback only
cluster() {  # cluster <name> <port>
  local d="$PHASE2B_WORK/$1"
  "$BIN/initdb" -D "$d/data" -U postgres --auth=trust --encoding=UTF8 --locale=C.UTF-8 --data-checksums >/dev/null
  mkdir -p "$d/sock"
  "$BIN/pg_ctl" -D "$d/data" -l "$OUT/$1-server.log" -w -o "-p $2 -c listen_addresses=$HOST -c unix_socket_directories=$d/sock" start >/dev/null
  log "$1: initdb + started on $HOST:$2"
}
stop_all() {
  for c in e17 x17; do
    [ -d "$PHASE2B_WORK/$c/data" ] || continue
    "$BIN/pg_ctl" -D "$PHASE2B_WORK/$c/data" -m fast stop >/dev/null 2>&1 || true
    rm -rf "$PHASE2B_WORK/$c/data"
  done
}
trap stop_all EXIT
cluster e17 "$E17"
psql_() { "$BIN/psql" -X -q -v ON_ERROR_STOP=1 -h "$HOST" -U postgres "$@"; }

# 3 ── the documented bootstrap
bootstrap() {  # bootstrap <port> <database>
  psql_ -p "$1" -d postgres -f - < "$ROOT/deploy/postgres/roles.sql" >/dev/null
  mapfile -t stmts < <(sed -n 's/^ *"\${PSQL\[@\]}" -d postgres -c "\(\(CREATE DATABASE\|REVOKE ALL ON DATABASE\|GRANT CONNECT ON DATABASE\) .*\)"$/\1/p' \
                         "$ROOT/deploy/postgres/setup_cluster.sh" | sed 's/\\"/"/g')
  [ "${#stmts[@]}" = 3 ] || { echo "setup_cluster.sh: expected 3 database statements, found ${#stmts[@]}" >&2; exit 1; }
  for s in "${stmts[@]}"; do psql_ -p "$1" -d postgres -c "${s//\$DB/$2}"; done
}
bootstrap "$E17" "$DB"
log "bootstrap: roles.sql + setup_cluster.sh database statements ($DB)"

# 4 ── every head, one revision at a time
mapfile -t HEADS < <(cd "$ROOT" && "$PY" database/phase2b/capture_i10.py --list-heads)
ADMIN="host=$HOST port=$E17 user=postgres dbname=postgres"
export HYPERCHAT_MIGRATION_DSN="postgresql+psycopg://hyperchat_migrator@$HOST:$E17/$DB"
for h in "${HEADS[@]}"; do
  (cd "$ROOT/database" && "$PY" -m alembic upgrade "$h" >/dev/null 2>"$OUT/alembic-$h.log")
  (cd "$ROOT" && "$PY" database/phase2b/capture_i10.py --admin "$ADMIN" --db "$DB" --head "$h" --out-dir "$OUT/captures")
done
[ "$(psql_ -p "$E17" -d "$DB" -Atc 'SELECT version_num FROM public.alembic_version')" = "${HEADS[-1]}" ]
unset HYPERCHAT_MIGRATION_DSN

# 5 ── reconcile against the committed derivation
(cd "$ROOT" && "$PY" database/phase2b/derive_i10.py --check)
cp "$ROOT/database/phase2b/derived/i10-derivation-pg17.json"* "$OUT/"
set +e
(cd "$ROOT" && "$PY" database/phase2b/compare_i10.py --derivation database/phase2b/derived/i10-derivation-pg17.json \
   --captures "$OUT/captures" --report "$OUT/compare-report.json")
compare_rc=$?
# the committed venue-A manifest (two venues must agree before Phase 2B closes): this run must reproduce it
(cd "$ROOT" && "$PY" database/phase2b/manifest.py --captures "$OUT/captures" --out "$OUT/manifest.json" \
   && "$PY" database/phase2b/manifest.py --captures "$OUT/captures" --check database/phase2b/evidence/venue-a-github-pg17.manifest.json)
manifest_rc=$?
[ "$compare_rc" = 0 ] && compare_rc=$manifest_rc
set -e

# 6 ── the activation tests: every I10 component's negative on a real catalog (fail-first rows of plan §6A)
suite() {  # suite <name> <port> <pytest args...>
  local name=$1 port=$2; shift 2
  local sysid datadir vnum
  sysid=$(psql_ -p "$port" -d postgres -Atc "SELECT system_identifier FROM pg_control_system()")
  datadir=$(psql_ -p "$port" -d postgres -Atc "SHOW data_directory")
  vnum=$(psql_ -p "$port" -d postgres -Atc "SHOW server_version_num")
  (cd "$ROOT" && HYPERCHAT_CI_DB_SETUP=1 PGHOST=$HOST PGPORT=$port PGUSER=postgres \
     bash .github/scripts/setup-test-db.sh hyperchat_phase2b_tests "$PY" >/dev/null)
  (cd "$ROOT/backend" && env HYPERCHAT_TEST_VERIFY_ADMIN="host=$HOST port=$port user=postgres dbname=postgres" \
     HYPERCHAT_TEST_AUTH_DB="hyperchat_phase2b_tests:$port" HYPERCHAT_TEST_PG_HOST=$HOST \
     HYPERCHAT_TEST_EXPECT_SYSID="$sysid" HYPERCHAT_TEST_EXPECT_PORT="$port" HYPERCHAT_TEST_EXPECT_DATADIR="$datadir" \
     HYPERCHAT_TEST_EXPECT_VERSION_NUM="$vnum" HYPERCHAT_TEST_QUARANTINE_DIR="$PHASE2B_WORK/quarantine" "$@" \
     "$PY" -m pytest -q -rs -p no:cacheprovider --timeout=600 --junitxml="$OUT/junit-$name.xml" \
     tests/payments/test_verify_db.py "${SUITE_ARGS[@]}")
  "$PY" "$ROOT/database/phase2b/junit_check.py" "$OUT/junit-$name.xml"
}
SUITE_ARGS=(-k "i10_act_pristine or i10_act_changed or rev7_c0_db")
suite e17 "$E17"
cluster x17 "$X17"
SUITE_ARGS=(-m exclusive_cluster -k "i10_act_migrator_edge")
suite x17 "$X17" HYPERCHAT_TEST_EXCLUSIVE_CLUSTER=1
[ -z "$(ls -A "$PHASE2B_WORK/quarantine")" ] || { echo "an exclusive cluster was quarantined (S8)" >&2; exit 1; }

# 7 ── environment and checksums
(cd "$ROOT" && "$PY" database/phase2b/environment.py --admin "$ADMIN" --pg-bin "$BIN" --out "$OUT/environment.json")
stop_all  # the server logs are final before they are summed
(cd "$OUT" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)
log "artefacts in $OUT ($(wc -l < "$OUT/SHA256SUMS") files); compare exit $compare_rc"
exit "$compare_rc"
