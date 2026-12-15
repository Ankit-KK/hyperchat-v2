#!/usr/bin/env bash
# Create (or re-check) a HyperChat PostgreSQL cluster and its roles. Idempotent.
#
#   setup_cluster.sh <version> <cluster> <port> [databases...]
#   setup_cluster.sh 17 hyperchat 5432 hyperchat          # production cluster, empty schema
#   setup_cluster.sh 15 restoretest 5433 hyperchat_dev    # dev DB next to the restore source (the shared VPS)
#   setup_cluster.sh 17 hyperchat_dev 5433 hyperchat_dev  # DEV on its own host (PostgreSQL 17, port unchanged)
#
# Never touches existing databases other than creating the listed ones (owned by hyperchat_owner).
set -euo pipefail

VER="$1"; CLUSTER="$2"; PORT="$3"; shift 3
HERE="$(cd "$(dirname "$0")" && pwd)"
CONF="/etc/postgresql/${VER}/${CLUSTER}"
PSQL=(sudo -u postgres psql -X -v ON_ERROR_STOP=1 -h /var/run/postgresql -p "$PORT")

if ! pg_lsclusters -h | awk '{print $1"/"$2}' | grep -qx "${VER}/${CLUSTER}"; then
  # UTF8 / C.UTF-8 explicitly, as DEV's database on 15/restoretest: never the caller's locale (a C locale gives SQL_ASCII)
  pg_createcluster "$VER" "$CLUSTER" --port="$PORT" --start-conf=auto --encoding=UTF8 --locale=C.UTF-8 -- --data-checksums
  pg_conftool "$VER" "$CLUSTER" set listen_addresses 'localhost'
fi

# The ident map of this cluster (Strix run 13): production and DEV differ, and an unknown cluster gets none.
case "$VER/$CLUSTER" in
  17/hyperchat)  IDENT="$HERE/pg_ident.production.conf" ;;  # the production API's users; no DEV user
  15/restoretest) IDENT="$HERE/pg_ident.conf" ;;
  17/hyperchat_dev) IDENT="$HERE/pg_ident.conf" ;;  # DEV on its own host: the DEV map, never the production users
  *) echo "setup_cluster: no ident map for cluster $VER/$CLUSTER (17/hyperchat, 15/restoretest or 17/hyperchat_dev)" >&2; exit 1 ;;
esac

# "start" also succeeds when the cluster is already running; it must run before the files change, so the
# server can check them (pg_hba_file_rules / pg_ident_file_mappings) before a reload uses them.
if ! pg_lsclusters -h | awk -v v="$VER" -v c="$CLUSTER" '$1==v && $2==c {print $4}' | grep -q online; then
  pg_ctlcluster "$VER" "$CLUSTER" start
fi

# pg_hba: the HyperChat peer line above the generic local rule (replaced when the template changed, e.g. a new
# role) and the terminal reject rules at the end. pg_ident: the "hyperchat" map made exactly this cluster's
# template, missing lines added and stale ones (the DEV user on production) removed. Each changed file is
# backed up first; a file the server reports an error in, or a reload after which postgres cannot connect,
# puts every backup back and stops here.
BACKUPS=()
sync_file() {  # sync_file <sync script> <template> <installed file>
  bash "$1" "$2" "$3" > "$3.new" || { rm -f "$3.new"; echo "setup_cluster: $(basename "$1") refused $3" >&2; exit 1; }
  if ! cmp -s "$3.new" "$3"; then
    local bak; bak="$3.bak-$(date +%Y%m%d%H%M%S)"
    cp -p "$3" "$bak" && BACKUPS+=("$bak:$3")
    install -o postgres -g postgres -m 640 "$3.new" "$3"
    diff "$bak" "$3" | sed "s|^|$(basename "$3"): |" || true
  fi
  rm -f "$3.new"
}
restore_backups() {
  local b
  for b in "${BACKUPS[@]}"; do install -o postgres -g postgres -m 640 "${b%%:*}" "${b#*:}"; done
  pg_ctlcluster "$VER" "$CLUSTER" reload
  echo "setup_cluster: $1; the previous pg_hba.conf / pg_ident.conf are back" >&2
  exit 1
}
sync_file "$HERE/sync_pg_hba.sh" "$HERE/pg_hba.conf" "$CONF/pg_hba.conf"
sync_file "$HERE/sync_pg_ident.sh" "$IDENT" "$CONF/pg_ident.conf"
ERRORS="$("${PSQL[@]}" -d postgres -Atc "SELECT (SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL)
                                              + (SELECT count(*) FROM pg_ident_file_mappings WHERE error IS NOT NULL)")" \
  || restore_backups "cannot read pg_hba_file_rules"
[ "$ERRORS" = 0 ] || restore_backups "the server reports $ERRORS error(s) in the new files"
pg_ctlcluster "$VER" "$CLUSTER" reload
"${PSQL[@]}" -d postgres -Atc "SELECT 1" >/dev/null || restore_backups "postgres cannot connect after the reload"

# Fed on stdin: the postgres OS user cannot read files in a root-only checkout.
"${PSQL[@]}" -d postgres -f - < "$HERE/roles.sql" >/dev/null

for DB in "$@"; do
  if ! "${PSQL[@]}" -d postgres -Atc "SELECT 1 FROM pg_database WHERE datname = '$DB'" | grep -q 1; then
    "${PSQL[@]}" -d postgres -c "CREATE DATABASE \"$DB\" OWNER hyperchat_owner"
  fi
  "${PSQL[@]}" -d postgres -c "REVOKE ALL ON DATABASE \"$DB\" FROM PUBLIC"
  "${PSQL[@]}" -d postgres -c "GRANT CONNECT ON DATABASE \"$DB\" TO hyperchat_migrator, hyperchat_app, hyperchat_worker, hyperchat_readonly, hyperchat_lifecycle, hyperchat_auth, hyperchat_stepup, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, hyperchat_rates, hyperchat_invoice_scan, hyperchat_ledger_poster, hyperchat_settle"
done

pg_lsclusters | awk -v v="$VER" -v c="$CLUSTER" 'NR==1 || ($1==v && $2==c)'
