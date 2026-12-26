#!/usr/bin/env bash
# Keeps one environment's services down and locked during a database restore, and starts them again afterwards
# (docs/backup-recovery.md, "Database corruption" and "VPS failure"). Run as root from a checkout of the release.
#
#   bash deploy/tools/restore-services.sh dev|prod stop         [APPROVAL] write down what is enabled; lock, stop and
#                                                               disable every unit that opens the database; check
#   bash deploy/tools/restore-services.sh dev|prod check        changes nothing; exit 0 only while all of that holds. Put
#                                                               it in front of every restore command: `... check && ...`
#   bash deploy/tools/restore-services.sh dev|prod start <oid>  [APPROVAL] <oid>: the database the sessions step printed.
#                                                               Verifier, API, its health and that very database; only
#                                                               then enable. If one fails, lock and stop all again
#
# Every command can be repeated, also after it was interrupted: `stop` completes what is missing and keeps the first
# list of enabled units, `start` begins only from a complete stop. No unit is enabled that is not on that list.
#
# Exit 0 = everything holds, 1 = something does not (do not go on), 2 = refused, nothing was changed (usage, not root, an
# unknown listener, another run). Every command it runs is printed with its result. No network: it asks systemd, the
# journal, the API's own listener and PostgreSQL's local socket. HYPERCHAT_RESTORE_PREFIX is for its tests only.
set -uo pipefail

usage() { echo "usage: $0 dev|prod stop | check | start <oid of the restored database>" >&2; exit 2; }
refuse() { echo "REFUSED: $*; nothing was changed" >&2; exit 2; }
[ $# -ge 2 ] || usage
case "$1" in
  dev)  ENV_=dev;  U=hyperchat;      PORT=8000 ;;
  prod) ENV_=prod; U=hyperchat-prod; PORT=8001 ;;
  *) usage ;;
esac
MODE="$2"
case "$MODE $#" in
  "stop 2" | "check 2") OID="" ;;
  "start 3") OID="$3"; [[ "$OID" =~ ^[1-9][0-9]*$ ]] || usage ;;
  *) usage ;;
esac
P="${HYPERCHAT_RESTORE_PREFIX:-}"
[ "$(id -u)" -eq 0 ] || [ -n "$P" ] || refuse "run it as root"

HERE="$(cd "$(dirname "$0")" && pwd)"
SELF="$HERE/$(basename "$0")"
cd /             # postgres may not enter root's directory
trap '' PIPE     # a lost terminal or `tee` must not end it half-way
SOCK="/run/$U-api.sock"
DIR="$P/var/lib/hyperchat-restore"  # unit names and times only
RECORD="$DIR/$ENV_.enabled"         # what was enabled before the first stop: written once, never changed
STOPPED="$DIR/$ENV_.stopped"        # when the last stop was complete, and which units had failed by then
ASSERTION="AssertPathExists=/nonexistent/database-restore"
CONDITION="ExecCondition=/bin/false"  # services only: systemd has it for no other kind of unit
# Every unit that opens the database, in the order in which they start again (a test compares it with deploy/systemd).
VERIFIER=("$U-stepup.socket" "$U-stepup.service")
LATER=("$U-worker.service" "$U-cleanup.timer" "$U-cleanup.service" "$U-alert-delivery.service"
  "$U-paymonitor.timer" "$U-paymonitor.service" "$U-paymonitor-stripe.timer" "$U-paymonitor-stripe.service"
  "$U-rates.timer" "$U-rates.service" "$U-invscan.timer" "$U-invscan.service"
  "$U-ledger-poster.timer" "$U-ledger-poster.service" "$U-settlement-sync.timer" "$U-settlement-sync.service")
ALL=("$U-api.socket" "$U-api.service" "${VERIFIER[@]}" "${LATER[@]}")

BAD=0
OUT=""
ok() { echo "OK    $*"; }
fail() { echo "FAIL  $*"; BAD=1; }
run() { echo "+ $*"; "$@"; local rc=$?; echo "  exit $rc"; return $rc; }
ask() { ask_quietly "$@"; local rc=$?; [ -z "$OUT" ] || printf '%s\n' "$OUT" | sed 's/^/  /'; return $rc; }
ask_quietly() { echo "+ $*"; OUT="$("$@")"; local rc=$?; echo "  exit $rc"; return $rc; }  # the caller shows what counts

# One answer per unit, in order, in ANSWERS. A missing answer is a failure, never "fine".
per_unit() {  # per_unit <systemctl arguments> -- <units>
  local args=() i
  while [ "$1" != -- ]; do args+=("$1"); shift; done; shift
  ask_quietly systemctl "${args[@]}" "$@"
  mapfile -t ANSWERS < <(printf '%s\n' "$OUT" | grep -v '^$')
  [ "${#ANSWERS[@]}" -eq $# ] || { fail "systemctl ${args[*]} did not answer for each of the $# units"; return 1; }
  for i in "${!ANSWERS[@]}"; do echo "  ${ANSWERS[$i]}  $1"; shift; done
}
all_are() {  # all_are <answer> <question> <units>
  local want="$1" question="$2" a; shift 2
  per_unit "$question" -- "$@" || return 1
  for a in "${ANSWERS[@]}"; do [ "$a" = "$want" ] || return 1; done
}

read_unit() {  # `cat` fails when a loaded lock file is gone from the disk: `stop` reloads, and locks again right after
  ask_quietly systemctl cat "$1" ||
    { [ "$MODE" = stop ] && run systemctl daemon-reload && ask_quietly systemctl cat "$1"; } || refuse "cannot read $1"
}
find_units() {  # UNITS: the installed ones; LOCKED: those a lock fits (all but masked ones); API: by its listener
  local i text socket service
  per_unit show -p LoadState --value -- "${ALL[@]}" || refuse "cannot read which units are installed"
  UNITS=(); LOCKED=()
  for i in "${!ALL[@]}"; do
    case "${ANSWERS[$i]}" in
      not-found) ;;
      masked) UNITS+=("${ALL[$i]}") ;;
      loaded) UNITS+=("${ALL[$i]}"); LOCKED+=("${ALL[$i]}") ;;
      *) refuse "${ALL[$i]} is '${ANSWERS[$i]}'" ;;
    esac
  done
  socket="${ANSWERS[0]}"; service="${ANSWERS[1]}"
  [ "$service" = loaded ] || refuse "$U-api.service is '$service'"
  read_unit "$U-api.service"
  text="$(grep -v '^[[:space:]]*#' <<<"$OUT")"
  if [ "$socket" = loaded ] && grep -qE -- '--fd 3( |$)' <<<"$text"; then
    read_unit "$U-api.socket"
    grep -qxF "ListenStream=$SOCK" <<<"$OUT" || refuse "$U-api.socket does not listen on $SOCK"
    API=("$U-api.socket" "$U-api.service"); LISTENER=socket
  elif [ "$socket" = not-found ] && grep -qE -- "--port $PORT( |\$)" <<<"$text"; then
    API=("$U-api.service"); LISTENER=port
  else
    refuse "unknown listener: the API is neither on $SOCK (--fd 3) nor on --port $PORT without a socket unit"
  fi
  echo "API units: ${API[*]} (listener: $LISTENER)"
}

# The lock: a drop-in with an assertion that never holds, and for a service also a condition that never holds. systemd
# then refuses to start a unit that is at rest: typed, by a socket or a timer, and after a reboot too. The lock does not
# hold a unit that is still running: `stop` stops those, and `check` fails while one is active. It counts only as systemd
# has it: `systemctl cat` shows a drop-in once it is loaded, and `systemctl show` the condition. The condition ends with
# exit code 1, so that code must not count as a success of the service (SuccessExitStatus=).
lock_file() { echo "$P/etc/systemd/system/$1.d/restore-lock.conf"; }
lock_text() {
  printf '[Unit]\n%s\n' "$ASSERTION"
  [[ "$1" != *.service ]] || printf '[Service]\n%s\n' "$CONDITION"
}
lock_is() {  # lock_is on|off <units>
  local want="$1" text u n c; shift
  if ! ask_quietly systemctl cat "$@"; then fail "cannot read the units"; return; fi
  text="$OUT"
  for u in "$@"; do
    n="$(grep -A 2 -xF "# $(lock_file "$u")" <<<"$text" | grep -cxF "$ASSERTION")"
    c="$n"  # a socket or a timer has no condition
    if [[ "$u" = *.service ]]; then
      ask_quietly systemctl show -p ExecCondition -p SuccessExitStatus "$u" || fail "cannot read the condition of $u"
      c="$(grep -cF "{ path=${CONDITION#*=} ; argv[]=${CONDITION#*=} ; ignore_errors=no ;" <<<"$OUT")"
      # systemd answers with this line even when no code is set
      [ "$want" = off ] || grep '^SuccessExitStatus=' <<<"$OUT" | grep -qvE '[= ]1( |$)' ||
        { c=0; echo "$u: SuccessExitStatus= has the exit code 1, or cannot be read"; }
    fi
    case "$want $n $c" in
      "on 1 1" | "off 0 0") ok "$u: lock $want" ;;
      *) fail "$u: lock is not $want" ;;
    esac
  done
  # an empty line in a later drop-in would take the assertion or the condition back
  ! grep -qE '^(Assert[A-Za-z]*|ExecCondition)=[[:space:]]*$' <<<"$text" || fail "a unit file clears the lock"
  per_unit show -p NeedDaemonReload --value -- "$@" || return
  for n in "${ANSWERS[@]}"; do [ "$n" = no ] || fail "systemd asks for a daemon-reload"; done
}
on_disk() {  # what `stop` changed: the lock files, the links that enabled a unit, the list; fails when the disk does
  local u text paths
  text="$(find "$P/etc/systemd/system" -maxdepth 1 -type d)" || return 1  # each *.d and each *.wants, and their parent
  mapfile -t paths <<<"$text"
  for u in "${LOCKED[@]}"; do paths+=("$(lock_file "$u")"); done
  [ ! -e "$RECORD" ] || paths+=("$RECORD" "$DIR" "${DIR%/*}")
  run sync "${paths[@]}" && run sync -d "${paths[@]}"  # not every `sync` reports a failed write without -d
}
unlock() {  # unlock <units>
  local u files=()
  for u in "$@"; do files+=("$(lock_file "$u")"); done
  run rm -f "${files[@]}" || give_up "remove the lock"
  run systemctl daemon-reload || give_up "daemon-reload"
  lock_is off "$@"
  [ $BAD -eq 0 ] || give_up "the lock is not off"
}

has_entry() { [ -f "$2" ] && grep -qxF "$1 $3" "$2"; }  # has_entry enabled|failed <file> <unit>
stop_time() { [ -f "$STOPPED" ] && sed -n 's/^stopped //p' "$STOPPED"; }
record_is_whole() {  # it exists, and every line names one unit of this environment
  [ -f "$RECORD" ] && [ -r "$RECORD" ] && ! grep -qvE "^enabled $U-[a-z-]+\.(socket|service|timer)$" "$RECORD"
}

starts_since() {  # the API's starts since <epoch>, in STARTS
  ask_quietly journalctl -q --no-pager -o cat -u "$U-api.service" -u "$U-api.socket" --since "@$1" || return 1
  STARTS="$(grep -E '^(Starting|Started|Listening on) ' <<<"$OUT")"
  [ -z "$STARTS" ] || printf '%s\n' "$STARTS" | sed 's/^/  /'
}

check() {  # changes nothing; adds to BAD
  local i since oldest
  lock_is on "${LOCKED[@]}"
  if per_unit is-active -- "${UNITS[@]}"; then
    for i in "${!UNITS[@]}"; do
      case "${ANSWERS[$i]}" in
        inactive) ;;
        failed) has_entry failed "$STOPPED" "${UNITS[$i]}" || fail "${UNITS[$i]} is failed, and was not at the stop" ;;
        *) fail "${UNITS[$i]} is ${ANSWERS[$i]}" ;;
      esac
    done
  fi
  if per_unit is-enabled -- "${UNITS[@]}"; then
    for i in "${!UNITS[@]}"; do
      case "${ANSWERS[$i]}" in
        disabled | static | masked | masked-runtime) ;;
        *) fail "${UNITS[$i]} is ${ANSWERS[$i]}" ;;
      esac
    done
  fi
  if [ "$LISTENER" = socket ]; then
    ask_quietly ss -xlH || fail "cannot list the listening sockets"
    OUT="$(grep -F "$SOCK" <<<"$OUT")"
  else
    ask_quietly ss -Hltn "sport = :$PORT" || fail "cannot list the listening ports"
  fi
  if [ -z "$OUT" ]; then ok "nothing listens for the API"; else fail "the API's listener is open: $OUT"; fi
  if record_is_whole; then ok "the list of enabled units is there"
  else fail "$RECORD is missing or damaged: put the list of the first stop's output back, one 'enabled <unit>' a line"; fi
  since="$(stop_time)"
  if ! [[ "$since" =~ ^[0-9]+$ ]]; then
    fail "no complete stop is recorded: run '$SELF $ENV_ stop' first"
    return
  fi
  echo "stopped at $(date -u -d "@$since" +'%Y-%m-%d %H:%M:%S UTC')"
  echo "+ journalctl -q --no-pager -o short-unix | head -n 1"
  oldest="$(journalctl -q --no-pager -o short-unix 2>/dev/null | head -n 1)"; oldest="${oldest%%.*}"
  if [[ "$oldest" =~ ^[0-9]+$ ]] && [ "$oldest" -lt "$since" ]; then ok "the journal reaches back to before the stop"
  else fail "the journal does not reach back to the stop: it cannot show whether the API was started"; fi
  if ! starts_since "$since"; then fail "cannot read the API's journal"
  elif [ -n "$STARTS" ]; then fail "the API was started after the stop"
  else ok "the API was not started since the stop"; fi
}

write_record() {  # before anything changes; returns 1 without a complete list: then nothing may be disabled
  local i list=""
  per_unit is-enabled -- "${UNITS[@]}" || return 1
  for i in "${!UNITS[@]}"; do
    case "${ANSWERS[$i]}" in
      enabled)
        list+="enabled ${UNITS[$i]}"$'\n'
        [ ! -e "$RECORD" ] || has_entry enabled "$RECORD" "${UNITS[$i]}" ||
          echo "NOTE  ${UNITS[$i]} is enabled now, but was not at the first stop: \`start\` will not enable it" ;;
      disabled | static | masked | masked-runtime) ;;
      *) [ -e "$RECORD" ] || { fail "${UNITS[$i]} is '${ANSWERS[$i]}': cannot write that down"; return 1; } ;;
    esac
  done
  if [ -e "$RECORD" ]; then
    echo "kept: the list of $(date -u -r "$RECORD" +'%Y-%m-%d %H:%M:%S UTC') ($RECORD)"
    record_is_whole || return 1
  else  # whole or not at all, and never over an older one
    echo "+ write $RECORD"
    (umask 077 && printf '%s' "$list" > "$RECORD.new") && run sync "$RECORD.new" && run ln "$RECORD.new" "$RECORD" || return 1
    run rm -f "$RECORD.new"
  fi
  echo "enabled before the first stop:"
  sed 's/^/  /' "$RECORD"
  [ -s "$RECORD" ] || echo "NOTE  nothing was enabled, so \`start\` will start nothing"
}

stop() {  # goes on after a failed step, because the next one still helps; returns by BAD
  local i u listed=1 earlier dirs=()
  trap '' INT TERM HUP  # complete it
  BAD=0
  write_record || { listed=0; fail "no list of the enabled units: they are locked and stopped, but not disabled"; }
  earlier="$(stop_time)"
  if [ "${1:-}" != after-start ] && [ -n "$earlier" ] && starts_since "$earlier" && [ -n "$STARTS" ]; then
    echo "NOTE  the API was started after the earlier stop (lines above): tell the owner before going on"
  fi
  # `check` fails without this file: it comes back only when all that is changed below is on disk
  run rm -f "$STOPPED" || fail "cannot remove $STOPPED"
  for u in "${LOCKED[@]}"; do dirs+=("$P/etc/systemd/system/$u.d"); done
  run install -d -m 755 "${dirs[@]}" || fail "no directory for the lock"
  for u in "${LOCKED[@]}"; do
    echo "+ write $(lock_file "$u")"
    lock_text "$u" > "$(lock_file "$u")" || fail "no lock file for $u"
  done
  run systemctl daemon-reload || fail "daemon-reload"
  run systemctl stop "${UNITS[@]}" || fail "systemctl stop"
  [ $listed -eq 0 ] || run systemctl disable "${LOCKED[@]}" || fail "systemctl disable"
  run sleep 1  # the time is in whole seconds: a start before the stop is not one after it
  if ! on_disk; then fail "the lock, or that the units are disabled, may not be on disk"
  elif per_unit is-active -- "${UNITS[@]}"; then
    echo "+ write $STOPPED"
    { echo "stopped $(date +%s)"
      for i in "${!UNITS[@]}"; do [ "${ANSWERS[$i]}" != failed ] || echo "failed ${UNITS[$i]}"; done
    } > "$STOPPED.new" && run mv -f "$STOPPED.new" "$STOPPED" || fail "cannot write $STOPPED"
  fi
  check
  return $BAD
}

give_up() {  # give_up <what failed>: back to locked and stopped
  trap '' INT TERM HUP
  echo "START FAILED: $1. Locking and stopping again."
  if stop after-start; then echo "NOT STARTED: $ENV_ is locked and stopped again"
  else echo "NOT STARTED, AND NOT LOCKED: see the FAIL lines above. Do not go on; tell the owner"; fi
  exit 1
}

# Which database: by oid, because a rename swaps names, never oids.
postgres() { ask sudo -u postgres psql -X -q -At -h /var/run/postgresql -p "$DB_PORT" -d postgres -c "$1"; }
setting() { sed -n "s/^$1=//p" "$FILE" | tail -n 1 | tr -d "\"'"; }  # one named line; the file is never printed
opens_the_restored_one() {  # <service>: its environment file names the database $OID, and that is open
  local name
  ask_quietly systemctl cat "$1" || { fail "cannot read $1"; return; }
  FILE="$(sed -n 's/^EnvironmentFile=//p' <<<"$OUT")"
  if [ "$(grep -c . <<<"$FILE")" != 1 ] || [ ! -r "$P$FILE" ] || grep -qE '^Environment=.*HYPERCHAT_DB_' <<<"$OUT"; then
    fail "$1: its database settings are not in one environment file"; return
  fi
  FILE="$P$FILE"
  name="$(setting HYPERCHAT_DB_NAME)"; DB_PORT="$(setting HYPERCHAT_DB_PORT)"; DB_USER="$(setting HYPERCHAT_DB_USER)"
  echo "$1 opens $name on port $DB_PORT ($FILE)"
  [[ "$(setting HYPERCHAT_DB_HOST)" =~ ^(/var)?/run/postgresql$ && "$name" =~ ^[a-z0-9_]+$ && "$DB_PORT" =~ ^[0-9]+$ ]] ||
    { fail "$1: unknown database settings"; return; }
  postgres "SELECT oid FROM pg_database WHERE datname = '$name' AND datallowconn AND datconnlimit NOT IN (0, -2)" ||
    { fail "cannot ask PostgreSQL on port $DB_PORT"; return; }
  if [ "$OUT" = "$OID" ]; then ok "$name is the database $OID, and it is open"
  else fail "$name is not the open database $OID, but '${OUT:-closed or missing}'"; fi
}
connected_to_it() {  # 0: the API is connected to $OID and no service to another one; 1: not (yet) connected; 2: another one
  postgres "SELECT DISTINCT format('%s %s', usename, datid) FROM pg_stat_activity WHERE usename LIKE 'hyperchat%' AND datid IS NOT NULL" ||
    return 1
  ! grep -qvE "^\$| $OID\$" <<<"$OUT" || return 2
  grep -qxF "$DB_USER $OID" <<<"$OUT"
}

healthy() {
  if [ "$LISTENER" = socket ]; then
    ask curl -fsS --noproxy '*' --max-time 5 --unix-socket "$P$SOCK" http://localhost/health
  else
    ask curl -fsS --noproxy '*' --max-time 5 "http://127.0.0.1:$PORT/health"
  fi && python3 -I -B "$HERE/api_socket_health.py" ready "$OUT"
}

authorized() {  # authorized <file>: V and A, the verifier's and the API's units on the list
  local u
  V=(); A=()
  for u in "${VERIFIER[@]}"; do ! has_entry enabled "$1" "$u" || V+=("$u"); done
  for u in "${API[@]}"; do ! has_entry enabled "$1" "$u" || A+=("$u"); done
  [ ${#A[@]} -gt 0 ]
}

finish() {  # the units that are still to start; the list is put away once every unit on it is enabled again
  local u rest=()
  if [ -f "$RECORD" ]; then
    for u in "${LATER[@]}"; do ! has_entry enabled "$RECORD" "$u" || all_are enabled is-enabled "$u" || rest+=("$u"); done
  fi
  [ ${#rest[@]} -gt 0 ] || [ ! -f "$RECORD" ] || run mv -f "$RECORD" "$RECORD.last" || exit 1
  echo "STARTED: $ENV_ API active on the database $OID, healthy, enabled"
  [ ${#rest[@]} -gt 0 ] || { echo "COMPLETE: every unit that was enabled before the stop is enabled again"; exit 0; }
  echo "Still down. Start them one at a time in this order, as the runbook's start step says; then run this start again:"
  for u in "${rest[@]}"; do
    [ "$u" != "$U-cleanup.timer" ] || echo "  (first HYPERCHAT_MEDIA_CLEANUP_HOLD=true in the environment file)"
    echo "  systemctl enable --now $u"
  done
  exit 0
}

again() {  # a start that was complete before: verify the same things, change no unit
  local list="$RECORD"
  [ -f "$list" ] || list="$RECORD.last"
  [ ! -e "$STOPPED" ] && authorized "$list" || return 0
  echo "no stop since the last start: verifying it"
  lock_is off "${LOCKED[@]}"
  opens_the_restored_one "$U-api.service"
  if [ $BAD -eq 0 ] && all_are active is-active "${V[@]}" "${API[@]}" && all_are enabled is-enabled "${V[@]}" "${A[@]}" &&
    healthy && connected_to_it; then finish; fi
  BAD=0
}

start() {
  local try up=0 service
  again
  check
  [ $BAD -eq 0 ] || { echo "NOT STARTED: not stopped and locked as it must be; nothing was changed. Run '$SELF $ENV_ stop' first"; exit 1; }
  authorized "$RECORD" || { echo "NOT STARTED: no API unit is on the list of enabled units; nothing was changed"; exit 1; }
  for service in "${V[@]}" "$U-api.service"; do  # the API last: DB_PORT and DB_USER stay its own
    [[ "$service" != *.service ]] || opens_the_restored_one "$service"
  done
  [ $BAD -eq 0 ] || { echo "NOT STARTED: the services would not open the database $OID; nothing was changed"; exit 1; }

  trap 'give_up interrupted' INT TERM HUP
  if [ ${#V[@]} -gt 0 ]; then
    unlock "${V[@]}"
    run systemctl start "${V[@]}" || give_up "start the verifier"
    all_are active is-active "${V[@]}" || give_up "the verifier is not active"
  fi
  unlock "${API[@]}"
  run systemctl start "${A[@]}" || give_up "start the API"
  for try in 1 2 3 4 5 6 7 8 9 10; do
    echo "health, attempt $try of 10"
    if healthy && all_are active is-active "${API[@]}"; then
      connected_to_it
      case $? in 0) up=1; break ;; 2) give_up "a service is connected to another database" ;; esac
    fi
    run sleep 1
  done
  [ $up -eq 1 ] || give_up "the API or its database is not healthy"
  run systemctl enable "${V[@]}" "${A[@]}" || give_up "enable the units"
  all_are enabled is-enabled "${V[@]}" "${A[@]}" || give_up "the units are not enabled"
  unlock "${LOCKED[@]}"  # the others: still stopped and disabled
  run rm -f "$STOPPED" || give_up "close the stop"
  trap - INT TERM HUP
  finish
}

find_units
if [ "$MODE" != check ]; then  # one at a time; `check` writes nothing
  run install -d -m 700 "$DIR" && exec 9> "$DIR/lock" && flock -n 9 || refuse "another run is at work, or $DIR cannot be written"
fi
case "$MODE" in
  stop) stop ;;
  check) check ;;
  start) start ;;
esac
if [ $BAD -eq 0 ]; then echo "LOCKED: $ENV_ is stopped, disabled and locked"; exit 0; fi
echo "NOT LOCKED: see the FAIL lines above; do not go on"
exit 1
