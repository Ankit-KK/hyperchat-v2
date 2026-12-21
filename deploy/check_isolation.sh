#!/usr/bin/env bash
# Read-only audit of one HyperChat environment's process and file isolation. Run as root on the server; it
# changes nothing. Prints one line per check (OK / FAIL); exit 0 when every check passed, 1 otherwise.
#
#   bash deploy/check_isolation.sh dev|prod
#
# Checks: the code the service runs (releases, `current`, and wherever their symlinks lead) and the env file are
# root-owned and not writable by the service user, so a compromised API cannot change code that later runs
# elsewhere (e.g. a verifier under another user); installed units run as the service user; the service account
# cannot log in; the cluster's pg_hba rule covers every HyperChat login role and takes effect (no earlier rule
# shadows it) and the file ends with the terminal reject rules; on the live cluster the roles show no attribute,
# membership or password drift (postgres/roles_audit.sh); pg_ident maps the service user to exactly its roles; the step-up verifier, once installed, is just
# as isolated under its own OS user, with no secrets, no network and a socket only the API's user can reach; the API
# itself listens only on its systemd socket, root:www-data 0660, and no HyperChat user is in group www-data (NV5-2);
# alert delivery and the payment monitor (0054, RG-1) each run from their own root-owned tree in their own group only.
# A systemd credential of alert delivery (its LoadCredential= drop-in) is a root:root 0600 file its user cannot read.
# DEV only: the DEV website's apps (web, admin, agency), once installed, each run from their own root-owned tree in
# hyperchat-frontend.slice, read no backend file, socket or database, and their env files name only their settings.
#
# HYPERCHAT_CHECK_PREFIX / _OWNER / _ROOTGROUP / _GROUP / _VGROUP / _PGROUP / _MOUNTINFO exist only for tests/test_deploy_isolation.py (a fake
# root owned by the test user; there, symlinks must be relative: an absolute one leaves the fake root and fails).
# On a server they stay unset. Needs namei (util-linux).
set -uo pipefail

case "${1:-}" in
  dev)  SVC=hyperchat;      OTHER=hyperchat-prod; APP=/opt/hyperchat;      ETC=/etc/hyperchat
        UNITS="hyperchat-api hyperchat-worker hyperchat-cleanup"; PGCONF=/etc/postgresql/15/restoretest
        PGPORT=5433; OWN_DB=hyperchat_dev
        VSVC=hyperchat-stepup;      VAPP=/opt/hyperchat-stepup;      VETC=/etc/hyperchat-stepup ;;
  prod) SVC=hyperchat-prod; OTHER=hyperchat;      APP=/opt/hyperchat-prod; ETC=/etc/hyperchat-prod
        UNITS="hyperchat-prod-api hyperchat-prod-worker hyperchat-prod-cleanup"; PGCONF=/etc/postgresql/17/hyperchat
        PGPORT=5432; OWN_DB=hyperchat
        VSVC=hyperchat-prod-stepup; VAPP=/opt/hyperchat-prod-stepup; VETC=/etc/hyperchat-prod-stepup ;;
  *) echo "usage: $0 dev|prod" >&2; exit 2 ;;
esac
# DEV's cluster: the shared VPS's 15/restoretest (default) or DEV's own PostgreSQL 17 host; same port and database.
if [ "$1" = dev ]; then
  case "${HYPERCHAT_DEV_CLUSTER:-15/restoretest}" in
    15/restoretest) ;;
    17/hyperchat_dev) PGCONF=/etc/postgresql/17/hyperchat_dev ;;
    *) echo "HYPERCHAT_DEV_CLUSTER must be 15/restoretest or 17/hyperchat_dev" >&2; exit 2 ;;
  esac
fi
HERE="$(cd "$(dirname "$0")" && pwd)"  # the checkout: the pg_hba template and the role audit
P="${HYPERCHAT_CHECK_PREFIX:-}"
OWNER="${HYPERCHAT_CHECK_OWNER:-root}"
ROOTGROUP="${HYPERCHAT_CHECK_ROOTGROUP:-root}"  # the group of root-only files (credentials)
GROUP="${HYPERCHAT_CHECK_GROUP:-$SVC}"
MOUNTINFO="${HYPERCHAT_CHECK_MOUNTINFO:-/proc/self/mountinfo}"
# The service user's database roles (pg_ident.conf / pg_ident.production.conf) and every login role (roles.sql).
SVC_ROLES="hyperchat_app hyperchat_auth hyperchat_lifecycle hyperchat_worker"
LOGIN_ROLES="hyperchat_alertdelivery hyperchat_app hyperchat_auth hyperchat_lifecycle hyperchat_migrator
             hyperchat_invoice_scan hyperchat_ledger_poster hyperchat_paymonitor hyperchat_payrecovery hyperchat_rates hyperchat_readonly hyperchat_settle hyperchat_stepup
             hyperchat_worker"
# The step-up verifier (S1): its environment may hold only these settings (app.stepup.config.ALLOWED_KEYS).
STEPUP_KEYS="HYPERCHAT_APP_ENV HYPERCHAT_LOG_LEVEL HYPERCHAT_DB_HOST HYPERCHAT_DB_PORT HYPERCHAT_DB_NAME
             HYPERCHAT_DB_STEPUP_USER HYPERCHAT_DB_LABEL HYPERCHAT_WEBAUTHN_RP_ID HYPERCHAT_WEBAUTHN_RP_NAME
             HYPERCHAT_WEBAUTHN_ORIGINS"
FAILED=0


ok() { echo "OK    $1"; }
fail() { echo "FAIL  $1"; FAILED=1; }
# check LABEL COMMAND [ARGS...]: OK only when the command exits 0 AND prints nothing, on stdout or stderr. A helper
# that breaks (a bash error, a missing tool, a traversal error) therefore fails the check; it can never pass it.
check() {
  local label="$1" out rc; shift
  out="$("$@" 2>&1)"; rc=$?
  if [ "$rc" -eq 0 ] && [ -z "$out" ]; then ok "$label"; return; fi
  fail "$label: $(printf '%s' "${out:-no output}" | head -5 | tr '\n' ' ')$([ "$rc" -eq 0 ] || echo " [exit $rc]")"
}
collect() {  # a helper's problems as lines, with a line for a non-zero exit, for lists built over a loop
  local out rc; out="$("$@" 2>&1)"; rc=$?
  [ -z "$out" ] || printf '%s\n' "$out"
  [ "$rc" -eq 0 ] || printf '%s exited %s\n' "$1" "$rc"
}
lines() { printf '%s' "$1" | sed '/^$/d'; }

walk() {  # namei -l of one path: from / on a server, from the fake root in tests
  if [ -z "$P" ]; then namei -l "$1"; else (cd "$P" && namei -l "${1#"$P"/}"); fi
}
unsafe_hops() {  # each directory, symlink hop and final target on the way to $1 that is missing, not $OWNER's, or
                 # group/other-writable (sticky directories such as /tmp included)
  walk "$1" 2>&1 | awk -v owner="$OWNER" -v path="${1#"$P"}" '
    NR == 1 && /^f: / { next }
    $1 !~ /^[-dlcbps][-rwxsStT][-rwxsStT][-rwxsStT][-rwxsStT][-rwxsStT][-rwxsStT][-rwxsStT][-rwxsStT][-rwxsStT]$/ {
      print path ": " $0; next }
    substr($1, 1, 1) == "l" { next }  # a link cannot be rewritten in place: its directory and its target are checked
    $2 != owner || substr($1, 6, 1) == "w" || substr($1, 9, 1) == "w" { print path ": " $1 " " $2 " " $NF }'
}
scan_tree() {  # files under $1 (links not followed) that are not $OWNER's or are group/other-writable; with
               # $2 = strict also any access for "other". find's errors are output too.
  local extra=(); [ "${2:-}" = strict ] && extra=(-o -perm /0007)
  find "$1" ! -type l \( ! -user "$OWNER" -o -perm /0022 "${extra[@]}" \) -print
}
mounts_under() {  # mount points strictly inside $1
  awk -v top="$1/" '{ m = $5; gsub(/\\040/, " ", m) } index(m, top) == 1 { print m }' "$MOUNTINFO"
}

# 1. Code: what the service executes is the application directory plus everything its symlinks lead to.
#    - The application directory is owned by $OWNER, never group/other-writable, and gives "other" nothing
#      (releases are root:<service> g+rX,g-w,o-rwx). find crosses mount points, so mounted content is judged like
#      the rest, and a mount point inside is refused outright.
#    - Every directory on the way to it, and every hop of every symlink (the intended `current`, the venv's python
#      and lib64) up to its final target, must be $OWNER's and not group/other-writable (namei).
#    - A symlink to a directory outside the application directory makes that directory one more root, scanned the
#      same way (recursively, mounts refused, its own symlinks followed in turn); "other" may read it (e.g.
#      /usr/lib). Each directory is scanned once, so directory cycles terminate; a link that cannot be resolved
#      (a loop, a missing target) or that points at a directory containing itself fails, and more than 50 linked
#      roots fail. Every find, namei and readlink error is reported, so a traversal error never passes.
audit_code() {  # audit_code DIR: section 1 for one application directory (the API's or the verifier's)
  local A="$1" R T L i CUR
  if [ -d "$P$A" ]; then
    check "release tree $A owned by $OWNER, not writable by group/other, no access for other" \
      scan_tree "$P$A" strict
    check "no writable directory on the way to $A" unsafe_hops "$P$A"
    ROOTS=("$P$A"); SEEN=$'\n'"$P$A"$'\n'; LINKS=""; LINKED=""; MOUNTS=""; i=0
    while [ "$i" -lt "${#ROOTS[@]}" ]; do
      R="${ROOTS[$i]}"; i=$((i + 1))
      if [ "$i" -gt 51 ]; then LINKED+="more than 50 symlinked directories"$'\n'; break; fi
      [ "$i" -eq 1 ] || LINKED+="$(collect scan_tree "$R")"$'\n'
      MOUNTS+="$(collect mounts_under "$R")"$'\n'
      while IFS= read -r -d '' L; do
        LINKS+="$(collect unsafe_hops "$L")"$'\n'
        if ! T="$(readlink -e "$L" 2>&1)"; then LINKS+="${L#"$P"}: cannot be resolved (loop or missing target)"$'\n'; continue; fi
        [ -d "$T" ] || continue
        case "$L/" in "$T"/*) LINKS+="${L#"$P"}: points at a directory that contains it (cycle)"$'\n'; continue ;; esac
        case "$T" in "$P$A" | "$P$A"/*) continue ;; esac  # inside the application directory: scanned already
        [ -z "$P" ] || case "$T" in "$P"/*) ;; *) continue ;; esac  # tests: left the fake root (unsafe_hops failed it)
        case "$SEEN" in *$'\n'"$T"$'\n'*) continue ;; esac
        SEEN+="$T"$'\n'; ROOTS+=("$T")
      done < <(find "$R" -type l -print0 2>/dev/null)  # find errors are already in scan_tree's output
    done
    check "every symlink under $A resolves only through $OWNER-owned, non-writable paths" lines "$LINKS"
    check "every directory reached through a symlink is $OWNER's and not writable by group/other, recursively" \
      lines "$LINKED"
    check "no mount point inside $A or a directory it links to" lines "$MOUNTS"
    CUR="$(readlink -f "$P$A/current" 2>/dev/null || true)"
    case "$CUR" in
      "$P$A"/releases/?*) ok "current -> ${CUR#"$P"}" ;;
      *) fail "current does not point into $A/releases/: ${CUR:-missing}" ;;
    esac
  else
    fail "$A missing"
  fi
}
audit_code "$APP"

# 2. Secrets: the env directory and file are root-owned; the file is <owner>:<service> 0640 or 0600.
if [ -f "$P$ETC/api.env" ]; then
  check "env directory $ETC owned by $OWNER, not writable by group/other" \
    find "$P$ETC" -maxdepth 0 \( ! -user "$OWNER" -o -perm /0022 \) -print
  check "no writable directory on the way to $ETC/api.env" unsafe_hops "$P$ETC/api.env"
  MODE="$(stat -c '%U:%G %a' "$P$ETC/api.env")"
  case "$MODE" in
    "$OWNER:$GROUP 640" | "$OWNER:$GROUP 600" | "$OWNER:$OWNER 600") ok "api.env is $MODE" ;;
    *) fail "api.env is $MODE (want $OWNER:$GROUP 640)" ;;
  esac
else
  fail "$ETC/api.env missing"
fi

# 3. Units: root-owned, not group/other-writable, running as the service user (never root, never the other env's).
for U in $UNITS; do
  F="$P/etc/systemd/system/$U.service"
  [ -f "$F" ] || { ok "$U.service not installed (skipped)"; continue; }
  check "$U.service owned by $OWNER, not writable by group/other" find "$F" \( ! -user "$OWNER" -o -perm /0022 \) -print
  USERLINE="$(grep -E '^User=' "$F" | tail -1)"
  [ "$USERLINE" = "User=$SVC" ] && ok "$U runs as $SVC" || fail "$U runs as '${USERLINE#User=}' (want $SVC)"
done

# 4. The service account: no login shell, no sudo/adm membership, not in the other environment's group.
privileged_groups() {
  local groups; groups="$(id -nG "$SVC")" || return 1
  printf '%s\n' $groups | grep -Ex "sudo|adm|wheel|root|$OTHER"
  return 0
}
if [ -z "$P" ]; then
  SHELL_="$(getent passwd "$SVC" | cut -d: -f7)"
  case "$SHELL_" in
    /usr/sbin/nologin | /sbin/nologin | /bin/false | /usr/bin/false) ok "$SVC has no login shell" ;;
    *) fail "$SVC login shell is '${SHELL_:-no such user}'" ;;
  esac
  check "$SVC is not in sudo/adm/wheel/root/$OTHER" privileged_groups
fi

# 5. PostgreSQL. The HyperChat pg_hba rule lists every login role AND takes effect: PostgreSQL uses the FIRST
#    matching rule, so no earlier "local" rule may match a HyperChat role (user column all, +group, @file or a
#    HyperChat role), and there may be no include directive or continuation line this audit cannot order.
#    pg_ident maps $SVC to exactly its roles and never maps the other environment's user.
hba_missing_roles() {
  local listed
  listed="$(grep -E '^[^#]*map=hyperchat([[:space:]]|$)' "$HBA" | awk '{print $3}' | tr ',' '\n' | sort -u)"
  comm -23 <(printf '%s\n' $LOGIN_ROLES | sort) <(printf '%s\n' "$listed") | sed 's/^/missing: /'
}
hba_order() {
  awk -v roles="$LOGIN_ROLES" '
    function competes(users,   list, k, m, u) {
      m = split(users, list, ",")
      for (k = 1; k <= m; k++) { u = list[k]; gsub(/"/, "", u); if (u == "all" || u ~ /^[+@]/ || u in want) return 1 }
      return 0
    }
    function stop(msg) { print msg; done = 1; exit }
    BEGIN { n = split(roles, r, " "); for (i = 1; i <= n; i++) want[r[i]] = 1 }
    { t = $0; sub(/#.*/, "", t) }
    t ~ /^[[:space:]]*$/ { next }
    { c = t; sub(/[[:space:]]+$/, "", c) }
    substr(c, length(c)) == "\\" { stop("line " NR " is a continuation line") }
    { split(t, f) }
    f[1] ~ /^include/ { stop("line " NR " is an include directive") }
    t ~ /map=hyperchat([[:space:]]|$)/ {
      if (hc) stop("more than one HyperChat rule (lines " hc " and " NR ")")
      if (f[1] != "local") stop("the HyperChat rule (line " NR ") is not a local rule")
      hc = NR; next
    }
    !hc && !shadow && f[1] == "local" && competes(f[3]) { shadow = "line " NR " (" f[1] " " f[2] " " f[3] ") comes first" }
    END {
      if (done) exit
      if (!hc) print "no HyperChat rule"
      else if (shadow) print "the HyperChat rule is shadowed: " shadow
    }' "$HBA"
}
hba_terminal() {  # Strix run 13: the template's terminal reject rules are the last rules of the file, in order
  local norm='{ sub(/#.*/, "") } NF { $1 = $1; print }'
  local want got
  want="$(grep -vE 'map=hyperchat([[:space:]]|$)' "$HERE/postgres/pg_hba.conf" | awk "$norm")"
  [ -n "$want" ] || { echo "no terminal rules in $HERE/postgres/pg_hba.conf"; return; }
  got="$(awk "$norm" "$HBA" | tail -n "$(printf '%s\n' "$want" | wc -l)")"
  [ "$got" = "$want" ] || printf 'the file ends with:\n%s\n' "$got"
}
HBA="$P$PGCONF/pg_hba.conf"; IDENT="$P$PGCONF/pg_ident.conf"
if [ -f "$HBA" ] && [ -f "$IDENT" ]; then
  check "pg_hba HyperChat rule covers every login role" hba_missing_roles
  check "pg_hba HyperChat rule takes effect (no earlier local rule matches its roles)" hba_order
  check "pg_hba ends with the terminal reject rules (local and host)" hba_terminal
  MAPPED="$(awk -v u="$SVC" '$1 == "hyperchat" && $2 == u {print $3}' "$IDENT" | sort -u | tr '\n' ' ')"
  WANT="$(printf '%s\n' $SVC_ROLES | sort | tr '\n' ' ')"
  [ "$MAPPED" = "$WANT" ] && ok "pg_ident maps $SVC to: $MAPPED" || fail "pg_ident maps $SVC to: '$MAPPED' (want '$WANT')"
  check "pg_ident never maps $OTHER" awk -v u="$OTHER" '$1 == "hyperchat" && $2 == u' "$IDENT"
  # 0053 (SEC-04, design §8.1, test 16): recovery is root's alone; the API and worker OS users can never reach it
  check "only root maps to hyperchat_payrecovery"     awk '$1 == "hyperchat" && $3 == "hyperchat_payrecovery" && $2 != "root"' "$IDENT"
  check "only $VSVC maps to hyperchat_stepup, and $VSVC to nothing else"    awk -v v="$VSVC" '$1 == "hyperchat" && (($3 == "hyperchat_stepup") != ($2 == v))' "$IDENT"
  # migration 0054: alert delivery and the payment monitor, each reachable from its own OS user only
  check "only $SVC-alerts maps to hyperchat_alertdelivery, and it to nothing else" awk -v v="$SVC-alerts" '$1 == "hyperchat" && (($3 == "hyperchat_alertdelivery") != ($2 == v))' "$IDENT"
  # migration 0088 (W8): the Stripe monitor's own OS user shares the role (OD-S08-1), never another OS user
  check "only $SVC-paymonitor and $SVC-stripemon map to hyperchat_paymonitor, and they to nothing else" awk -v v="$SVC-paymonitor" -v w="$SVC-stripemon" '$1 == "hyperchat" && (($3 == "hyperchat_paymonitor") != ($2 == v || $2 == w))' "$IDENT"
  # migration 0065 (F-1): the exchange-rate writer, reachable from its own OS user only
  check "only $SVC-rates maps to hyperchat_rates, and it to nothing else" awk -v v="$SVC-rates" '$1 == "hyperchat" && (($3 == "hyperchat_rates") != ($2 == v))' "$IDENT"
  # migration 0077 (D2): the agency invoice PDF scanner, reachable from its own OS user only (its sandbox user: none)
  check "only $SVC-invscan maps to hyperchat_invoice_scan, and it to nothing else" awk -v v="$SVC-invscan" '$1 == "hyperchat" && (($3 == "hyperchat_invoice_scan") != ($2 == v))' "$IDENT"
  # migration 0087: the ledger poster, reachable from its own OS user only
  check "only $SVC-ledger maps to hyperchat_ledger_poster, and it to nothing else" awk -v v="$SVC-ledger" '$1 == "hyperchat" && (($3 == "hyperchat_ledger_poster") != ($2 == v))' "$IDENT"
  # migration 0099 (A5): the read-only settlement sync, reachable from its own OS user only
  check "only $SVC-settle maps to hyperchat_settle, and it to nothing else" awk -v v="$SVC-settle" '$1 == "hyperchat" && (($3 == "hyperchat_settle") != ($2 == v))' "$IDENT"
else
  fail "$PGCONF/pg_hba.conf or pg_ident.conf missing"
fi
# The rule matches database "all", so the database ACLs decide which databases the runtime roles reach (security
# audit run-4): no runtime role may CONNECT to any database but this environment's (postgres and the templates hold
# no data). Fix with deploy/postgres/narrow_database_acl.sh. Live cluster only: the test fake root has none.
# Every non-superuser LOGIN role counts, not only those of roles.sql (security audit run-5, 4.2): the cluster's
# generic "local all all peer" rule below the HyperChat rule lets the service OS user log in as any role of the same
# name, such as the legacy role "hyperchat" on DEV, which keeps CONNECT on hyperchat_restore_test after R2. There is
# no exception for the ETL source: it reads hyperchat_restore_test as postgres (read-only) or a reader role no
# service user can reach (backend-readiness-plan.md R4), so this check stays FAIL until R2b (audit N7: REVOKE that
# role's own CONNECT, narrow_database_acl.sh --apply-r2b) or R4 (ALTER ROLE hyperchat NOLOGIN) is applied.
# hyperchat_migrator is the only exception: root alone maps to it, and it creates databases.
foreign_db_reach() {
  (cd / && sudo -u postgres psql -X -q -At -h /var/run/postgresql -p "$PGPORT" -d postgres -c "
    SELECT d.datname || ': ' || string_agg(r.rolname, ' ' ORDER BY r.rolname)
    FROM pg_database d CROSS JOIN pg_roles r
    WHERE d.datname NOT IN ('$OWN_DB', 'postgres', 'template0', 'template1')
      AND r.rolcanlogin AND NOT r.rolsuper AND r.rolname <> 'hyperchat_migrator'
      AND has_database_privilege(r.rolname, d.datname, 'CONNECT')
    GROUP BY d.datname ORDER BY 1")
}
# Strix run 13: the roles are exactly as roles.sql designs them (attributes, connection limits, settings, no
# membership but hyperchat_owner -> hyperchat_migrator and, for 0114's history reader, hyperchat_history ->
# hyperchat_owner, no password). Use the script of the installed release: deploy/README.md has the order. roles_audit.sh runs roles.sql in a transaction
# that is rolled back and prints what it would change; nothing is changed. Live cluster only.
roles_drift() {
  bash "$HERE/postgres/roles_audit.sh" | (cd / && sudo -u postgres psql -X -q -At -v ON_ERROR_STOP=1     -h /var/run/postgresql -p "$PGPORT" -d postgres -f -)
}
if [ -z "$P" ]; then
  check "no non-superuser login role (HyperChat or legacy) can connect to another database on :$PGPORT" foreign_db_reach
  check "the HyperChat roles are as roles.sql designs them (no attribute, membership or password drift)" roles_drift
fi

# 6. The step-up verifier (S1): its own OS user, release tree, environment and socket. Its code is audited like the
#    API's (section 1); its environment holds only verifier settings (names checked, values never printed); the
#    socket is <verifier>:<API group> 0660 and the service has no network; neither user is in the other's group.
stepup_env_extra() { grep -oE '^[A-Za-z0-9_]+=' "$1" | tr -d '=' | grep -vxF -f <(printf '%s\n' $STEPUP_KEYS); return 0; }
unit_value() { grep -E "^$2=" "$1" | tail -1 | cut -d= -f2-; }
VUNIT="$P/etc/systemd/system/$(basename "$VAPP").service"; VSOCK="${VUNIT%.service}.socket"
if [ ! -f "$VUNIT" ] && [ ! -e "$P$VAPP" ]; then
  ok "step-up verifier not installed (skipped)"
else
  audit_code "$VAPP"
  if [ -f "$P$VETC/stepup.env" ]; then
    check "no writable directory on the way to $VETC/stepup.env" unsafe_hops "$P$VETC/stepup.env"
    MODE="$(stat -c '%U:%G %a' "$P$VETC/stepup.env")"
    case "$MODE" in
      "$OWNER:${HYPERCHAT_CHECK_VGROUP:-$VSVC} 640" | "$OWNER:$OWNER 600") ok "stepup.env is $MODE" ;;
      *) fail "stepup.env is $MODE (want $OWNER:$VSVC 640)" ;;
    esac
    check "stepup.env holds only verifier settings (no application secrets)" stepup_env_extra "$P$VETC/stepup.env"
  else
    fail "$VETC/stepup.env missing"
  fi
  for F in "$VUNIT" "$VSOCK"; do
    [ -f "$F" ] || { fail "${F#"$P"} missing"; continue; }
    check "${F#"$P"} owned by $OWNER, not writable by group/other" find "$F" \( ! -user "$OWNER" -o -perm /0022 \) -print
  done
  if [ -f "$VUNIT" ] && [ -f "$VSOCK" ]; then
    WANT="$VSVC $VSVC yes AF_UNIX"
    GOT="$(unit_value "$VUNIT" User) $(unit_value "$VUNIT" Group) $(unit_value "$VUNIT" PrivateNetwork) $(unit_value "$VUNIT" RestrictAddressFamilies)"
    [ "$GOT" = "$WANT" ] && ok "verifier runs as $VSVC without network" || fail "verifier unit: '$GOT' (want '$WANT')"
    WANT="$VSVC $SVC 0660"
    GOT="$(unit_value "$VSOCK" SocketUser) $(unit_value "$VSOCK" SocketGroup) $(unit_value "$VSOCK" SocketMode)"
    [ "$GOT" = "$WANT" ] && ok "verifier socket is $VSVC:$SVC 0660" || fail "verifier socket: '$GOT' (want '$WANT')"
    LIVE="$P$(unit_value "$VSOCK" ListenStream)"
    if [ -S "$LIVE" ]; then
      MODE="$(stat -c '%U:%G %a' "$LIVE")"
      [ "$MODE" = "$VSVC:$SVC 660" ] && ok "live socket is $MODE" || fail "live socket ${LIVE#"$P"} is $MODE"
    fi
  fi
  if [ -z "$P" ]; then
    SHELL_="$(getent passwd "$VSVC" | cut -d: -f7)"
    case "$SHELL_" in
      /usr/sbin/nologin | /sbin/nologin | /bin/false | /usr/bin/false) ok "$VSVC has no login shell" ;;
      *) fail "$VSVC login shell is '${SHELL_:-no such user}'" ;;
    esac
    cross_groups() {
      local a b; a="$(id -nG "$SVC")" || return 1; b="$(id -nG "$VSVC")" || return 1
      printf '%s\n' $a | grep -Ex "$VSVC|sudo|adm|wheel|root" | sed "s/^/$SVC is in /"
      printf '%s\n' $b | grep -Ex "$SVC|$OTHER|sudo|adm|wheel|root" | sed "s/^/$VSVC is in /"
      return 0
    }
    check "$SVC and $VSVC share no group" cross_groups
  fi
fi

# 7. The API's listener (security audit run-5, NV5-2): a systemd socket only nginx (group www-data) and root reach,
#    never a TCP port. 127.0.0.1 is shared by every OS user on this VPS, so a loopback port let the other environment's
#    user connect and forge X-Forwarded-For. The unit and socket are checked as installed, the live socket's owner,
#    group and mode as created, and (on the server) that nothing listens on the old port and that no HyperChat user is
#    in group www-data.
AUNIT_NAME="${UNITS%% *}"; AUNIT="$P/etc/systemd/system/$AUNIT_NAME.service"; ASOCK="${AUNIT%.service}.socket"
ASOCK_PATH="/run/$AUNIT_NAME.sock"; case "$1" in dev) OLD_PORT=8000 ;; prod) OLD_PORT=8001 ;; esac
if [ ! -f "$ASOCK" ]; then
  fail "${ASOCK#"$P"} missing: the API still listens on loopback TCP (NV5-2; deploy/tools/api-socket-install.sh)"
else
  check "${ASOCK#"$P"} owned by $OWNER, not writable by group/other" find "$ASOCK" \( ! -user "$OWNER" -o -perm /0022 \) -print
  WANT="$ASOCK_PATH root www-data 0660 no"
  GOT="$(unit_value "$ASOCK" ListenStream) $(unit_value "$ASOCK" SocketUser) $(unit_value "$ASOCK" SocketGroup) $(unit_value "$ASOCK" SocketMode) $(unit_value "$ASOCK" Accept)"
  [ "$GOT" = "$WANT" ] && ok "API socket unit is $ASOCK_PATH root:www-data 0660" || fail "API socket unit: '$GOT' (want '$WANT')"
  api_listens_on_tcp() {  # the installed API unit takes fd 3 from its socket and binds nothing itself
    local cmd; cmd="$(sed -e ':a' -e '/\\$/N; s/\\\n//; ta' "$AUNIT" | grep -E '^ExecStart=')" || { echo "no ExecStart"; return 0; }
    case "$cmd" in *"--fd 3"*) ;; *) echo "ExecStart has no --fd 3" ;; esac
    case "$cmd" in *--host* | *--port* | *--uds* | *forwarded-allow-ips*) echo "ExecStart binds or trusts TCP: $cmd" ;; esac
    grep -qxF "Requires=$AUNIT_NAME.socket" "$AUNIT" || echo "no Requires=$AUNIT_NAME.socket"
    return 0
  }
  check "${AUNIT#"$P"} listens only on its socket" api_listens_on_tcp
  LIVE="$P$ASOCK_PATH"
  if [ -S "$LIVE" ]; then
    MODE="$(stat -c '%U:%G %a' "$LIVE")"
    [ "$MODE" = "root:www-data 660" ] && ok "live API socket is $MODE" || fail "live API socket ${LIVE#"$P"} is $MODE (want root:www-data 660)"
  elif [ -z "$P" ]; then
    fail "live API socket $ASOCK_PATH missing (is $AUNIT_NAME.socket active?)"
  fi
fi
if [ -z "$P" ]; then
  old_port_open() { ss -Hltn "sport = :$OLD_PORT" 2>&1; return 0; }
  check "nothing listens on TCP port $OLD_PORT (the old API port)" old_port_open
  www_data_members() {  # only nginx may connect: nobody else in group www-data (whole group, run-6), no other process
    local gid
    gid="$(getent group www-data | cut -d: -f3)" || { echo "group www-data missing"; return 0; }
    { getent group www-data | cut -d: -f4 | tr ',' '\n'
      getent passwd | awk -F: -v g="$gid" '$4 == g { print $1 }'
    } | grep -v -x -e '' -e www-data | sed 's/^/user in group www-data: /' || true
    ps -o comm= -u www-data 2>/dev/null | grep -vx nginx | sort -u | sed 's/^/process running as www-data: /' || true
    return 0
  }
  check "nobody but nginx is in group www-data or runs as www-data (only nginx reaches the API sockets)" www_data_members
fi

# 8. Alert delivery and the payment monitor (migration 0054, RG-1), the rate writer (0065) and the invoice scanner
#    (migration 0077 (D2)): each its own OS user, its own root-owned release
#    tree (/opt/<user>, root:<user> 0750: a copy of the API's release, deploy/tools/release-trees.sh) and its own env
#    file (root:<user> 0640). Its code is audited like the API's (section 1) and must also be in its own group
#    throughout; its unit runs as that user, from that tree, with no supplementary group. On the server the user is in
#    no group but its own, reads its own release and cannot reach api.env, the API's release, the step-up socket or the other process's tree
#    and env file (checked with runuser, as that user). Skipped while neither the unit nor the tree is installed.
reach_problems() {  # reach_problems USER: what USER can reach that it must not, and its own release if it cannot read it
  local u="$1" path
  # systemd reads EnvironmentFile as root, so the user never needs its env file; reading its own release is what
  # makes a broken runuser fail closed here
  runuser -u "$u" -- /usr/bin/test -r "$PAPP/current/backend/RELEASE" || echo "$u cannot read its own release"
  # $CREDS: its own systemd credential files (root-only; systemd hands the process a private copy)
  for path in "$ETC/api.env" "$APP/current/backend/RELEASE" "$OAPP/current/backend/RELEASE" "$OENV" $CREDS; do
    ! runuser -u "$u" -- /usr/bin/test -r "$path" || echo "$u can read $path"
  done
  ! runuser -u "$u" -- /usr/bin/test -x "$APP" || echo "$u can enter $APP"
  ! runuser -u "$u" -- /usr/bin/test -w "/run/$VSVC.sock" || echo "$u can connect to the step-up socket /run/$VSVC.sock"
  return 0
}
supplementary_groups() { grep -E '^[[:space:]]*SupplementaryGroups[[:space:]]*=' "$1"; [ "$?" -le 1 ]; }  # a match is output
own_group_only() { local g; g="$(id -nG "$1")" || return 1; [ "$g" = "$1" ] || echo "$1 is in: $g (want only $1)"; return 0; }
# Fields: OS user suffix, unit name, env file, the other process (its tree and env file it must not reach), and last
# the module with its arguments. The Stripe monitor (0088, W8) must not reach the Razorpay monitor's env file.
for PROC in "alerts alert-delivery alert-delivery.env paymonitor paymonitor.env alert_delivery" \
            "paymonitor paymonitor paymonitor.env alerts alert-delivery.env paymonitor" \
            "stripemon paymonitor-stripe stripemon.env paymonitor paymonitor.env paymonitor --provider stripe" \
            "rates rates rates.env paymonitor paymonitor.env public.exchange_rates" \
            "invscan invscan invscan.env rates rates.env agency.invoice_scan" \
            "ledger ledger-poster ledger-poster.env paymonitor paymonitor.env ledger.poster" \
            "settle settlement-sync settlement-sync.env invscan invscan.env ledger.settlement_sync"; do
  read -r SUFFIX UNITNAME ENVNAME OSUFFIX OENVNAME MODULE <<<"$PROC"
  PU="$SVC-$SUFFIX"; PAPP="/opt/$PU"; PENV="/etc/$PU/$ENVNAME"; OAPP="/opt/$SVC-$OSUFFIX"; OENV="/etc/$SVC-$OSUFFIX/$OENVNAME"
  PUNIT="$P/etc/systemd/system/$SVC-$UNITNAME.service"; PG="${HYPERCHAT_CHECK_PGROUP:-$PU}"
  if [ ! -f "$PUNIT" ] && [ ! -e "$P$PAPP" ]; then ok "$SVC-$UNITNAME not installed (skipped)"; continue; fi
  audit_code "$PAPP"
  if [ -d "$P$PAPP" ]; then
    MODE="$(stat -c '%U:%G %a' "$P$PAPP")"
    [ "$MODE" = "$OWNER:$PG 750" ] && ok "$PAPP is $MODE" || fail "$PAPP is $MODE (want $OWNER:$PG 750)"
    check "release tree $PAPP is group $PG throughout (no other process's group)" \
      find "$P$PAPP" ! -type l ! -group "$PG" -print
  fi
  if [ -f "$P$PENV" ]; then
    check "no writable directory on the way to $PENV" unsafe_hops "$P$PENV"
    MODE="$(stat -c '%U:%G %a' "$P$PENV")"
    case "$MODE" in
      "$OWNER:$PG 640" | "$OWNER:$OWNER 600") ok "$ENVNAME is $MODE" ;;
      *) fail "$PENV is $MODE (want $OWNER:$PU 640)" ;;
    esac
  else
    fail "$PENV missing"
  fi
  if [ -f "$PUNIT" ]; then
    check "${PUNIT#"$P"} owned by $OWNER, not writable by group/other" find "$PUNIT" \( ! -user "$OWNER" -o -perm /0022 \) -print
    WANT="$PU $PU $PAPP/current/backend $PAPP/current/venv/bin/python -m app.$MODULE $PENV"
    GOT="$(unit_value "$PUNIT" User) $(unit_value "$PUNIT" Group) $(unit_value "$PUNIT" WorkingDirectory) $(unit_value "$PUNIT" ExecStart) $(unit_value "$PUNIT" EnvironmentFile)"
    [ "$GOT" = "$WANT" ] && ok "$SVC-$UNITNAME runs as $PU from $PAPP" || fail "$SVC-$UNITNAME unit: '$GOT' (want '$WANT')"
    check "$SVC-$UNITNAME has no supplementary group" supplementary_groups "$PUNIT"
  else
    fail "${PUNIT#"$P"} missing"
  fi
  # The alert bot's token as a systemd credential (DEV drop-in payment-alert-bot.conf): its file is root:root 0600, so
  # only systemd reads it (the process gets a private copy) and the OS user cannot. Only stat, never the content.
  # The token file at its known path is audited whenever it exists, drop-in or not (it is on the host before one).
  CREDS=""
  [ "$SUFFIX" != alerts ] || [ ! -e "$P/etc/$PU/payment-alert-bot.token" ] || CREDS="/etc/$PU/payment-alert-bot.token"
  if [ -d "$PUNIT.d" ]; then
    check "${PUNIT#"$P"}.d drop-ins owned by $OWNER, not writable by group/other" \
      find "$PUNIT.d" \( ! -user "$OWNER" -o -perm /0022 \) -print
  fi
  # credentials of the unit itself (the Stripe monitor's key, 0088) and of its drop-ins
  CREDS="$(printf '%s\n' "$CREDS" $(cat "$PUNIT" "$PUNIT.d"/*.conf 2>/dev/null \
    | sed -n 's/^[[:space:]]*LoadCredential[[:space:]]*=[^:]*://p') | sort -u)"
  while IFS= read -r SRC; do
    [ -n "$SRC" ] || continue
    if [ -f "$P$SRC" ] && [ ! -L "$P$SRC" ]; then
      CMODE="$(stat -c '%U:%G %a' "$P$SRC")"
      [ "$CMODE" = "$OWNER:$ROOTGROUP 600" ] && ok "credential file $SRC is $CMODE" \
        || fail "credential file $SRC is $CMODE (want $OWNER:$ROOTGROUP 600)"
      check "no writable directory on the way to $SRC" unsafe_hops "$P$SRC"
    else
      fail "credential file $SRC missing or not a regular file"
    fi
  done <<<"$CREDS"
  if [ -z "$P" ]; then
    SHELL_="$(getent passwd "$PU" | cut -d: -f7)"
    case "$SHELL_" in
      /usr/sbin/nologin | /sbin/nologin | /bin/false | /usr/bin/false) ok "$PU has no login shell" ;;
      *) fail "$PU login shell is '${SHELL_:-no such user}'" ;;
    esac
    check "$PU is in its own group only" own_group_only "$PU"
    check "$PU reads only its own tree and env file (not api.env, the API release, the step-up socket or $OAPP)" \
      reach_problems "$PU"
  fi
done

# 9. The DEV website (deploy/README.md "DEV website on Oracle"), DEV only: web, admin and agency each run as their own
#    user from their own root-owned tree (audited like the API's code), in hyperchat-frontend.slice, with an env file
#    naming only that app's settings, no database mapping, and a unit that hides every backend path. On the server the
#    user is in its own group only, has no login shell, and cannot read api.env or reach the API socket.
#    Skipped while neither the unit nor the tree of an app is installed.
FRONTEND_SETTINGS_web="HYPERCHAT_MEDIA_BASE_URL HYPERCHAT_REVALIDATE_SECRET WEB_HOST_MAP"
FRONTEND_SETTINGS_admin="ADMIN_HOSTS"
FRONTEND_SETTINGS_agency="AGENCY_HOSTS INVOICE_UPLOAD_ORIGIN"
frontend_env_extra() {  # frontend_env_extra FILE APP: settings the app may not have
  local allowed="FRONTEND_SETTINGS_$2"
  grep -oE '^[[:space:]]*[A-Za-z0-9_]+=' "$1" | tr -d ' \t=' | grep -vxF -f <(printf '%s\n' ${!allowed}); return 0
}
frontend_unit_hides() {  # frontend_unit_hides UNIT: backend paths missing from its InaccessiblePaths
  local want hidden
  hidden="$(sed -e ':a' -e '/\\$/N; s/\\\n//; ta' "$1" | sed -n 's/^InaccessiblePaths=//p' | tr ' ' '\n' | sed 's/^-//')"
  for want in /etc/hyperchat /opt/hyperchat /run/hyperchat-api.sock /run/hyperchat-stepup.sock /run/postgresql \
              /var/lib/postgresql /var/backups; do
    grep -qxF "$want" <<<"$hidden" || echo "$1 does not hide $want"
  done
  return 0
}
frontend_reach() {  # frontend_reach USER TREE: backend files and sockets USER can reach outside its sandbox
  local u="$1" path
  # the positive control: reading its own release is what makes a broken runuser or a missing user fail here
  runuser -u "$u" -- /usr/bin/test -r "$2/current/RELEASE" || echo "$u cannot read its own release"
  for path in "$ETC/api.env" "$APP/current/backend/RELEASE"; do
    ! runuser -u "$u" -- /usr/bin/test -r "$path" || echo "$u can read $path"
  done
  ! runuser -u "$u" -- /usr/bin/test -w /run/hyperchat-api.sock || echo "$u can connect to /run/hyperchat-api.sock"
  return 0
}
if [ "$1" = dev ]; then
  SLICE="$P/etc/systemd/system/hyperchat-frontend.slice"
  for FAPP in web admin agency; do
    FU="hyperchat-$FAPP"; FTREE="/opt/$FU"; FUNIT="$P/etc/systemd/system/$FU.service"; FENV="/etc/$FU/$FAPP.env"
    if [ ! -f "$FUNIT" ] && [ ! -e "$P$FTREE" ]; then ok "$FU not installed (skipped)"; continue; fi
    audit_code "$FTREE"
    if [ -f "$FUNIT" ]; then
      check "${FUNIT#"$P"} owned by $OWNER, not writable by group/other" find "$FUNIT" \( ! -user "$OWNER" -o -perm /0022 \) -print
      WANT="$FU $FU hyperchat-frontend.slice $FTREE/current/apps/$FAPP"
      GOT="$(unit_value "$FUNIT" User) $(unit_value "$FUNIT" Group) $(unit_value "$FUNIT" Slice) $(unit_value "$FUNIT" WorkingDirectory)"
      [ "$GOT" = "$WANT" ] && ok "$FU runs as $FU in hyperchat-frontend.slice from $FTREE" || fail "$FU unit: '$GOT' (want '$WANT')"
      OOM="$(unit_value "$FUNIT" OOMScoreAdjust)"
      [ "${OOM:-0}" -gt 0 ] 2>/dev/null && ok "$FU is ended before the backend under memory pressure (OOMScoreAdjust $OOM)" \
        || fail "$FU OOMScoreAdjust '${OOM:-unset}' (want > 0)"
      check "$FU has no supplementary group" supplementary_groups "$FUNIT"
      check "$FU hides the backend's files, sockets and database" frontend_unit_hides "$FUNIT"
    else
      fail "${FUNIT#"$P"} missing"
    fi
    if [ -f "$P$FENV" ]; then
      MODE="$(stat -c '%U:%G %a' "$P$FENV")"
      case "$MODE" in "$OWNER:${HYPERCHAT_CHECK_FGROUP:-$FU} 640" | "$OWNER:$OWNER 600") ok "$FAPP.env is $MODE" ;; *) fail "$FENV is $MODE (want $OWNER:$FU 640)" ;; esac
      check "$FAPP.env names only $FAPP's settings (no database setting or backend secret)" frontend_env_extra "$P$FENV" "$FAPP"
    else
      ok "$FENV absent (optional)"
    fi
    check "pg_ident never maps $FU" awk -v u="$FU" '$1 == "hyperchat" && $2 == u' "$IDENT"
    if [ -z "$P" ]; then
      SHELL_="$(getent passwd "$FU" | cut -d: -f7)"
      case "$SHELL_" in
        /usr/sbin/nologin | /sbin/nologin | /bin/false | /usr/bin/false) ok "$FU has no login shell" ;;
        *) fail "$FU login shell is '${SHELL_:-no such user}'" ;;
      esac
      check "$FU is in its own group only" own_group_only "$FU"
      check "$FU cannot read api.env or the API release, or reach the API socket" frontend_reach "$FU" "$FTREE"
    fi
  done
  if [ -f "$SLICE" ]; then
    for key in MemoryMax MemorySwapMax CPUQuota CPUWeight TasksMax; do
      [ -n "$(unit_value "$SLICE" "$key")" ] && ok "hyperchat-frontend.slice sets $key" || fail "hyperchat-frontend.slice has no $key"
    done
  elif [ -e "$P/etc/systemd/system/hyperchat-web.service" ] || [ -e "$P/opt/hyperchat-web" ]; then
    fail "hyperchat-frontend.slice missing while a website app is installed"
  fi
fi

exit "$FAILED"
