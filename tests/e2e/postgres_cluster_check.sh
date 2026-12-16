#!/usr/bin/env bash
# Strix run 13: run deploy/postgres/setup_cluster.sh for real on a THROWAWAY PostgreSQL 15 cluster shaped like DEV
# (15/restoretest :5433) and a 17 cluster shaped like production (17/hyperchat :5432), both first set up the OLD
# way (the DEV ident map appended once, an older copy of it), then prove with real OS users and peer connections:
#   - the terminal reject rules end pg_hba and lock nobody out: postgres (normal and replication connections),
#     root (migrator, operator roles), every service OS user to exactly its roles, the backup script, pg_restore;
#   - the ident map becomes exactly each cluster's template (the DEV user's lines leave production), idempotently;
#   - a broken file is refused by the server's own check and every backup put back; the roles audit is empty after
#     setup and lists drift (an attribute, a stray membership, a password) that a re-run of setup removes.
# It also prints what it does NOT close: the same-name path of the generic "local all all peer" rule (the legacy
# DEV role "hyperchat"), which only a reject above that rule (or R4: NOLOGIN) would close.
# Only in a disposable container, as root, with PGDG postgresql-15 and -17, sudo and util-linux installed:
#     HYPERCHAT_THROWAWAY_CONTAINER=1 bash tests/e2e/postgres_cluster_check.sh
# It refuses to run when any cluster exists (never a real server).
set -euo pipefail
[ "${HYPERCHAT_THROWAWAY_CONTAINER:-}" = 1 ] || { echo "refusing: throwaway containers only" >&2; exit 2; }
[ "$(id -u)" = 0 ] || { echo "refusing: needs root (as on the server)" >&2; exit 2; }
[ -z "$(pg_lsclusters -h 2>/dev/null)" ] || { echo "refusing: a cluster already exists" >&2; exit 2; }
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PG="$ROOT/deploy/postgres"
SOCK=/var/run/postgresql
fail=0
ok() { echo "ok    $1"; }
bad() { echo "FAIL  $1"; fail=1; }
expect() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1: got '$2', want '$3'"; fi; }
# can <os user> <port> <role> <db>: connects over the Unix socket as that OS user (root runs psql itself)
can() {
  local who="$1" port="$2" role="$3" db="$4" run=()
  [ "$who" = root ] || run=(runuser -u "$who" --)
  [ "$( (cd / && "${run[@]}" psql -X -At -h "$SOCK" -p "$port" -U "$role" -d "$db" -c "SELECT current_user") 2>/dev/null)" = "$role" ]
}
allowed() { if can "$@"; then ok "$1 -> $3 on :$2"; else bad "$1 cannot reach $3 on :$2 (locked out)"; fi; }
denied() { if can "$@"; then bad "$1 reaches $3 on :$2 (must be denied)"; else ok "$1 -/-> $3 on :$2 (denied)"; fi; }
sql() { (cd / && runuser -u postgres -- psql -X -q -At -v ON_ERROR_STOP=1 -h "$SOCK" -p "$1" -d postgres -c "$2"); }
audit() { bash "$PG/roles_audit.sh" | (cd / && runuser -u postgres -- psql -X -q -At -v ON_ERROR_STOP=1 -h "$SOCK" -p "$1" -d postgres -f - 2>&1); }
fields() { awk '!/^[[:space:]]*(#|$)/ && $1 == "hyperchat" {print $1, $2, $3}' "$1"; }
rules() { awk '{ sub(/#.*/, "") } NF { $1 = $1; print }' "$1"; }

for u in hyperchat hyperchat-stepup hyperchat-alerts hyperchat-paymonitor hyperchat-rates hyperchat-invscan hyperchat-pdfcheck hyperchat-ledger \
         hyperchat-prod hyperchat-prod-stepup hyperchat-prod-alerts hyperchat-prod-paymonitor hyperchat-prod-rates \
         hyperchat-prod-invscan hyperchat-prod-pdfcheck hyperchat-prod-ledger mallory; do
  id "$u" >/dev/null 2>&1 || useradd -r -M -s /usr/sbin/nologin "$u"
done
trap 'pg_dropcluster 15 restoretest --stop >/dev/null 2>&1 || true; pg_dropcluster 17 hyperchat --stop >/dev/null 2>&1 || true' EXIT

# ── the OLD state: clusters set up before this change (setup_cluster.sh appended the DEV map once) ──────────────
for c in "15 restoretest 5433" "17 hyperchat 5432"; do
  set -- $c
  pg_createcluster "$1" "$2" --port="$3" --start-conf=auto -- --data-checksums >/dev/null
  pg_conftool "$1" "$2" set listen_addresses 'localhost'
  grep -v '^#' "$PG/pg_ident.conf" | grep -v '^\s*$' | head -n 9 >> "/etc/postgresql/$1/$2/pg_ident.conf"
done
pg_ctlcluster 15 restoretest start
sql 5433 "CREATE ROLE hyperchat LOGIN"  # the legacy DEV role (R4 would make it NOLOGIN)

# ── setup, twice: the second run changes nothing ──────────────────────────────────────────────────────────────
bash "$PG/setup_cluster.sh" 15 restoretest 5433 hyperchat_dev >/dev/null
bash "$PG/setup_cluster.sh" 17 hyperchat 5432 hyperchat >/dev/null
snap() { sha256sum /etc/postgresql/*/*/pg_hba.conf /etc/postgresql/*/*/pg_ident.conf; ls /etc/postgresql/*/*/ | grep -c bak- || true; }
before="$(snap)"
bash "$PG/setup_cluster.sh" 15 restoretest 5433 hyperchat_dev >/dev/null
bash "$PG/setup_cluster.sh" 17 hyperchat 5432 hyperchat >/dev/null
expect "a second setup run changes no file and makes no backup" "$(snap)" "$before"

for c in "15 restoretest 5433 pg_ident.conf" "17 hyperchat 5432 pg_ident.production.conf"; do
  set -- $c; conf="/etc/postgresql/$1/$2"
  expect "$1/$2: the hyperchat ident map is exactly $4" "$(fields "$conf/pg_ident.conf")" "$(fields "$PG/$4")"
  expect "$1/$2: the terminal rules end pg_hba" "$(rules "$conf/pg_hba.conf" | tail -n 2)" \
    "$(printf 'local all all reject\nhost all all all reject')"
  expect "$1/$2: the server reports no error in pg_hba / pg_ident" \
    "$(sql "$3" "SELECT (SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL) + (SELECT count(*) FROM pg_ident_file_mappings WHERE error IS NOT NULL)")" 0
  expect "$1/$2: the server loaded the terminal rules last" \
    "$(sql "$3" "SELECT string_agg(type || ' ' || auth_method, ',' ORDER BY line_number) FROM (SELECT * FROM pg_hba_file_rules ORDER BY line_number DESC LIMIT 2) t")" \
    "local reject,host reject"
  expect "$1/$2: the roles audit is empty" "$(audit "$3")" ""
done
expect "production: no DEV user in the ident map" "$(awk '$1 == "hyperchat" && $2 == "hyperchat"' /etc/postgresql/17/hyperchat/pg_ident.conf)" ""

# ── nobody legitimate is locked out ────────────────────────────────────────────────────────────────────────────
for c in "5433 hyperchat_dev hyperchat" "5432 hyperchat hyperchat-prod"; do
  set -- $c; port="$1" db="$2" svc="$3"
  allowed postgres "$port" postgres postgres
  allowed postgres "$port" postgres "$db"
  for role in hyperchat_migrator hyperchat_app hyperchat_worker hyperchat_readonly hyperchat_auth hyperchat_payrecovery; do
    allowed root "$port" "$role" "$db"
  done
  for role in hyperchat_app hyperchat_worker hyperchat_lifecycle hyperchat_auth; do allowed "$svc" "$port" "$role" "$db"; done
  allowed "$svc-stepup" "$port" hyperchat_stepup "$db"
  allowed "$svc-alerts" "$port" hyperchat_alertdelivery "$db"
  allowed "$svc-paymonitor" "$port" hyperchat_paymonitor "$db"
  allowed "$svc-rates" "$port" hyperchat_rates "$db"  # 0065 (F-1)
  allowed "$svc-invscan" "$port" hyperchat_invoice_scan "$db"  # migration 0077 (D2)
  denied "$svc-pdfcheck" "$port" hyperchat_invoice_scan "$db"  # its sandbox user reaches no role
  denied "$svc-pdfcheck" "$port" hyperchat_app "$db"
  allowed "$svc-ledger" "$port" hyperchat_ledger_poster "$db"  # 0087: the ledger poster
  if (cd / && runuser -u postgres -- psql -X -At "host=$SOCK port=$port user=postgres dbname=replication replication=true" \
        -c IDENTIFY_SYSTEM) >/dev/null 2>&1; then ok "postgres replication connection on :$port"
  else bad "postgres cannot open a replication connection on :$port (locked out)"; fi
  denied "$svc" "$port" hyperchat_migrator "$db"
  denied "$svc" "$port" hyperchat_stepup "$db"
  denied root "$port" hyperchat_stepup "$db"
  denied mallory "$port" hyperchat_app "$db"
  if (cd / && runuser -u mallory -- psql -X -At "host=127.0.0.1 port=$port user=hyperchat_app dbname=$db" -c "SELECT 1" \
        </dev/null) >/dev/null 2>&1; then bad "mallory reaches hyperchat_app over loopback TCP"
  else ok "mallory -/-> hyperchat_app over loopback TCP (no password exists)"; fi
done
denied hyperchat 5432 hyperchat_app hyperchat              # the DEV API user cannot reach production
denied hyperchat-prod 5433 hyperchat_app hyperchat_dev     # nor production's user DEV

# The backup script, for real, in each environment's own mode (paths it insists on exist only in this container),
# then the restore the rollback scripts use (pg_restore as postgres into a new database).
mkdir -p /var/lib/hyperchat-kyc && echo witness > /var/lib/hyperchat-kyc/dev.witness && echo witness > /var/lib/hyperchat-kyc/prod.witness
for c in "dev 5433 hyperchat_dev /var/backups/hyperchat-dev 15" "prod 5432 hyperchat /var/backups/hyperchat 17"; do
  set -- $c
  install -d -o root -g root -m 700 "$4"  # as the backup units create it
  (cd / && runuser -u postgres -- psql -X -q -h "$SOCK" -p "$2" -d "$3" -c "CREATE TABLE IF NOT EXISTS backup_probe (id int)")
  # (the script refuses an archive without entries: real databases are never empty)
  if HYPERCHAT_BACKUP_ENV="$1" bash "$ROOT/deploy/backup/hyperchat-pgbackup.sh" >/tmp/backup-"$1".log 2>&1; then
    dump="$(ls -t "$4"/"$3"_*.dump | head -n 1)"
    ok "backup script ($1) wrote $(basename "$dump")"
    sql "$2" "CREATE DATABASE restore_probe OWNER hyperchat_owner"
    # as x_rollback.sh does it: the root-only dump on stdin, pg_restore as postgres over the socket
    if (cd / && runuser -u postgres -- "/usr/lib/postgresql/$5/bin/pg_restore" --exit-on-error --single-transaction -h "$SOCK" -p "$2" -d restore_probe) \
         < "$dump" >/tmp/restore-"$2".log 2>&1; then ok "pg_restore as postgres on :$2"
    else bad "pg_restore as postgres failed on :$2: $(tail -n 3 /tmp/restore-"$2".log | tr '\n' ' ')"; fi
    sql "$2" "DROP DATABASE restore_probe"
  else
    bad "backup script ($1) failed: $(tail -n 3 /tmp/backup-"$1".log | tr '\n' ' ')"
  fi
done

# ── a broken file is refused before the reload, and every backup goes back ────────────────────────────────────
broken="$(mktemp -d)"; cp -a "$PG/." "$broken/"
sed -i 's/peer map=hyperchat$/peer map=hyperchat clientcert=verify-full/' "$broken/pg_hba.conf"  # invalid for local
hba_before="$(sha256sum < /etc/postgresql/15/restoretest/pg_hba.conf)"
if bash "$broken/setup_cluster.sh" 15 restoretest 5433 hyperchat_dev >/tmp/broken.log 2>&1; then
  bad "setup accepted a pg_hba the server reports an error in"
else
  grep -q "previous pg_hba.conf / pg_ident.conf are back" /tmp/broken.log && ok "setup refused the broken pg_hba and restored it" \
    || bad "setup failed without restoring: $(tail -n 2 /tmp/broken.log | tr '\n' ' ')"
fi
expect "pg_hba.conf is the previous file again" "$(sha256sum < /etc/postgresql/15/restoretest/pg_hba.conf)" "$hba_before"
allowed hyperchat 5433 hyperchat_app hyperchat_dev
rm -rf "$broken"

# ── role drift: listed by the audit, removed by the next setup run ────────────────────────────────────────────
sql 5432 "ALTER ROLE hyperchat_app CREATEDB" >/dev/null
sql 5432 "GRANT pg_read_all_data TO hyperchat_worker" >/dev/null
sql 5432 "ALTER ROLE hyperchat_readonly PASSWORD 'drift'" >/dev/null
drift="$(audit 5432)"
for want in "role hyperchat_app" "membership pg_read_all_data -> hyperchat_worker" "password set: hyperchat_readonly"; do
  case "$drift" in *"$want"*) ok "the audit lists: $want" ;; *) bad "the audit misses: $want" ;; esac
done
bash "$PG/setup_cluster.sh" 17 hyperchat 5432 hyperchat >/dev/null 2>&1
expect "after setup only the password is left (setup never sets one)" "$(audit 5432)" "password set: hyperchat_readonly"
sql 5432 "ALTER ROLE hyperchat_readonly PASSWORD NULL" >/dev/null
expect "the roles audit is empty again" "$(audit 5432)" ""

# ── what this change does not close (reported, not shipped) ───────────────────────────────────────────────────
if can hyperchat 5433 hyperchat postgres; then
  echo "NOTE  the DEV service user still logs in as the legacy role 'hyperchat' through the generic 'local all all peer'"
  echo "      rule above the terminal reject (unchanged by this change; closing it = a reject above that rule, or R4)"
fi

[ "$fail" = 0 ] && echo "PASS" || { echo "FAILED"; exit 1; }
