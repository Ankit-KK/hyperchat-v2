#!/usr/bin/env bash
# Keeps one environment's services down and locked during a database restore, and starts them again afterwards
# (docs/backup-recovery.md, "Database corruption" and "VPS failure"). Run as root from a checkout of the release.
#
#   bash deploy/tools/restore-services.sh dev|prod stop         [APPROVAL] write down what is enabled; lock, stop and
#                                                               disable every unit that opens the database; check
#   bash deploy/tools/restore-services.sh dev|prod check        changes nothing; exit 0 only while all of that holds. Put
#                                                               it in front of every restore command: `... check && ...`
#   bash deploy/tools/restore-services.sh dev|prod look         changes nothing. Before a planned stop: would it know which
#                                                               database is in use, and do all services open that one?
#   bash deploy/tools/restore-services.sh dev|prod restore <set> <new database>
#                                                               [APPROVAL] <set>: its path without .dump. Shows its time
#                                                               and asks for it, makes the new database and restores the
#                                                               set into it. Only one made here can be started afterwards
#   bash deploy/tools/restore-services.sh dev|prod start <oid>  [APPROVAL] <oid>: the database the sessions step printed.
#                                                               It must be the right one by the script's own record
#                                                               (restore_databases.py). Verifier, API, its health and
#                                                               that very database; only then enable. If one fails, lock
#                                                               and stop all again. This part runs as a systemd service
#                                                               of its own, which cleans up when it is killed
#   bash deploy/tools/restore-services.sh dev|prod give-up      [APPROVAL] back to the database that was in use, while the
#                                                               services have never opened the restored one
#   bash deploy/tools/restore-services.sh dev|prod original <oid>
#                                                               [APPROVAL for this number] a person says which database
#                                                               was in use, when the record cannot
#
# `look`, `stop` and `start` take `--code <folder>` at the end: backend/ and venv/ for the three steps, which `postgres`
# must be able to read and only root may change. Without it: this checkout, and the Python of the running release.
#
# Every command can be repeated, also after it was interrupted: `stop` completes what is missing and keeps the first
# list of enabled units, `restore` and `start` begin only from a complete stop. No unit is enabled that is not on that list.
#
# Exit 0 = everything holds, 1 = something does not (do not go on), 2 = refused, nothing was changed (usage, not root, an
# unknown listener, another run). Every command it runs is printed with its result. No network: it asks systemd, the
# journal, the API's own listener and PostgreSQL's local socket. HYPERCHAT_RESTORE_PREFIX is for its tests only,
# never for root.
set -uo pipefail

usage() { echo "usage: $0 dev|prod look | stop | check | restore <set> <new database> | start <oid> | give-up | original <oid>" >&2; exit 2; }
refuse() { echo "REFUSED: $*; nothing was changed" >&2; exit 2; }
[ $# -ge 2 ] || usage
case "$1" in
  dev)  ENV_=dev;  U=hyperchat;      PORT=8000 ;;
  prod) ENV_=prod; U=hyperchat-prod; PORT=8001 ;;
  *) usage ;;
esac
MODE="$2"
CODE=""
if [ $# -ge 4 ] && [ "${*: -2:1}" = --code ]; then
  CODE="${*: -1}"
  [[ "$MODE" =~ ^(look|stop|start)$ && "$CODE" = /* ]] || usage
  set -- "${@:1:$#-2}"
fi
case "$MODE $#" in
  "look 2" | "stop 2" | "check 2" | "give-up 2" | "clean-up 2") OID="" ;;
  "start 3" | "original 3" | "unlocking 4") OID="$3"; [[ "$OID" =~ ^[1-9][0-9]*$ ]] || usage ;;
  "restore 4") SET="$3"; NEW="$4"; [[ "$SET" = /* && "$NEW" =~ ^[a-z][a-z0-9_]{0,62}$ ]] || usage ;;
  *) usage ;;
esac
P="${HYPERCHAT_RESTORE_PREFIX:-}"
if [ "$(id -u)" -eq 0 ]; then [ -z "$P" ] || refuse "HYPERCHAT_RESTORE_PREFIX is set: root would look in the wrong place"
else [ -n "$P" ] || refuse "run it as root"; fi

HERE="$(cd "$(dirname "$0")" && pwd)"
SELF="$HERE/$(basename "$0")"
cd /             # postgres may not enter root's directory
trap '' PIPE     # a lost terminal or `tee` must not end it half-way
SOCK="/run/$U-api.sock"
DIR="$P/var/lib/hyperchat-restore"  # unit names and times only
RECORD="$DIR/$ENV_.enabled"         # what was enabled before the first stop: written once, never changed
STOPPED="$DIR/$ENV_.stopped"        # when the last stop was complete, and which units had failed by then
DATABASES="$DIR/$ENV_.databases"     # which databases existed then, and which one is right (restore_databases.py)
MARK="$DIR/$ENV_.starting"           # a start is unlocking: there from before the first lock goes until all is done
SERVICE="hyperchat-restore-start-$ENV_.service"
ASSERTION="AssertPathExists=/nonexistent/database-restore"
CONDITION="ExecCondition=/bin/false"  # services only: systemd has it for no other kind of unit
SERVICE_LOCK="Restart=no"$'\n'"SuccessExitStatus="  # nothing brings it back, and the condition's exit code is no success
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

unfinished() { fail "a start ended before it was complete: run '$SELF $ENV_ stop' first"; }
read_unit() {  # `cat` fails when a loaded lock file is gone from the disk: `stop` reloads, and locks again right after
  if ask_quietly systemctl cat "$1"; then return; fi
  if [ "$MODE" = stop ]; then
    if run systemctl daemon-reload && ask_quietly systemctl cat "$1"; then return; fi
  elif [ -e "$MARK" ]; then  # a start that was killed between its lock files and the reload: `stop` puts that right
    unfinished
    echo "$1 cannot be read; nothing was changed"
    exit 1
  fi
  refuse "cannot read $1"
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
# exit code 1, so that code must not count as a success of the service (SuccessExitStatus=). Drop-ins are read
# in the order of their names; `check` asks systemd what is in force.
lock_file() { echo "$P/etc/systemd/system/$1.d/zz-restore-lock.conf"; }
lock_text() {
  printf '[Unit]\n%s\n' "$ASSERTION"
  [[ "$1" != *.service ]] || printf '[Service]\n%s\n%s\n' "$CONDITION" "$SERVICE_LOCK"
}
lock_is() {  # lock_is on|off <units>
  local want="$1" text u n c; shift
  if ! ask_quietly systemctl cat "$@"; then fail "cannot read the units"; return; fi
  text="$OUT"
  for u in "$@"; do
    n="$(grep -A 2 -xF "# $(lock_file "$u")" <<<"$text" | grep -cxF "$ASSERTION")"
    c="$n"  # a socket or a timer has no condition
    if [[ "$u" = *.service ]]; then
      ask_quietly systemctl show -p ExecCondition -p SuccessExitStatus -p Restart "$u" || fail "cannot read the condition of $u"
      c="$(grep -cF "{ path=${CONDITION#*=} ; argv[]=${CONDITION#*=} ; ignore_errors=no ;" <<<"$OUT")"
      # systemd answers with this line even when no code is set
      [ "$want" = off ] || grep '^SuccessExitStatus=' <<<"$OUT" | grep -qvE '[= ]1( |$)' ||
        { c=0; echo "$u: SuccessExitStatus= has the exit code 1, or cannot be read"; }
      [ "$want" = off ] || grep -qxF Restart=no <<<"$OUT" || { c=0; echo "$u: it would restart by itself"; }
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
  [ ! -e "$DATABASES" ] || paths+=("$DATABASES")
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
  [ ! -e "$MARK" ] || unfinished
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
  [ ! -e "$MARK" ] || echo "NOTE  a start ended before it was complete"
  write_databases  # the services are what matters now: it never fails the stop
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
    run rm -f "$MARK" || fail "cannot remove $MARK"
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
# A search path of its own: only PostgreSQL's own functions answer.
in_database() { ask_quietly timeout --foreground -k 5 20 sudo -u postgres env PGOPTIONS='-c search_path=pg_catalog' psql -X -q -At -h /var/run/postgresql -p "$DB_PORT" -d "$1" -c "$2"; }
databases() { python3 -I -B "$HERE/restore_databases.py" "$@"; }  # the record and its rule
settings_of() {  # <service>: DB_NAME, DB_PORT and DB_USER of its one environment file, never printed; or WHY. 3: no such file
  local file said
  ask_quietly systemctl cat "$1" || { WHY="cannot read $1"; return 1; }
  file="$(sed -n 's/^EnvironmentFile=//p' <<<"$OUT")"
  if [ "$(grep -c . <<<"$file")" != 1 ] || grep -qE '^Environment=.*HYPERCHAT_DB_' <<<"$OUT"; then
    WHY="$1: its database settings are not in one environment file"; return 1
  fi
  [ -e "$P$file" ] || { WHY="$1: $file is missing"; return 3; }
  said="$(databases settings "$P$file")" || { WHY="$1 ($file): $said"; return 1; }
  read -r DB_NAME DB_PORT DB_USER <<<"$said"
  echo "$1 opens $DB_NAME on port $DB_PORT ($file)"
}
server() {  # DB_PORT, by the API's settings; without its file by the only cluster of this machine; or WHY
  local more
  settings_of "$U-api.service"
  case $? in 0) return ;; 3) ;; *) return 1 ;; esac
  DB_NAME=- DB_USER=-
  read -r DB_PORT more < <(pg_lsclusters -h | awk '{ print $3 }' | xargs)
  [ -n "$DB_PORT" ] && [ -z "$more" ] ||
    { WHY="$WHY, and this machine does not have exactly one PostgreSQL cluster: put that file in place first"; return 1; }
  echo "$WHY; the only PostgreSQL cluster of this machine is on port $DB_PORT"
}
seen() {  # ANSWER: which databases there are, then what each of the environment holds; or WHY
  local name question
  in_database postgres "$(databases sql)" || { WHY="cannot ask PostgreSQL on port $DB_PORT"; return 1; }
  ANSWER="$OUT"
  printf '%s\n' "$OUT" | sed 's/^/  /'
  question="$(databases inside)"
  while read -r name; do
    if [ -z "$name" ]; then continue; fi
    if in_database "$name" "$question" < /dev/null; then ANSWER+=$'\n'"$OUT"; else echo "NOTE  $name cannot be read"; fi
  done <<<"$(databases names <<<"$ANSWER")"
}
write_databases() {  # what exists before anything is restored: at the first stop, or later if that could not
  local when=again active said
  if [ ! -e "$RECORD" ]; then when=first; elif [ -e "$DATABASES" ]; then echo "kept: $DATABASES"; return; fi
  # of an earlier restore: put away, never deleted, for its lists of tables
  [ $when = again ] || [ ! -e "$DATABASES" ] || run mv -f "$DATABASES" "$DATABASES.last"
  ask systemctl is-active "$U-api.service"
  active="${OUT:-unknown}"
  if server && seen; then
    echo "+ write $DATABASES"
    if said="$(databases stopped "$DATABASES" $when "$DB_NAME" "$DB_USER" "$active" <<<"$ANSWER")"; then echo "NOTE  $said"; return; fi
    WHY="$said"
  fi
  echo "NOTE  $WHY"
  echo "NOTE  which databases exist is not written down: \`restore\` and \`start\` refuse until a later stop has done it"
}
services_open() {  # services_open <units on the list>: NAMES, what every installed service opens, or fails for each that is unclear
  local u port="" bad=0
  NAMES=()
  for u in "${VERIFIER[@]}" "${LATER[@]}" "$U-api.service"; do  # the API last: DB_NAME, DB_PORT and DB_USER stay its own
    [[ "$u" = *.service && " ${LOCKED[*]} " = *" $u "* ]] || continue  # a masked one cannot start
    settings_of "$u"
    case $? in
      0) if [ "${port:=$DB_PORT}" = "$DB_PORT" ]; then NAMES+=("$DB_NAME"); else fail "$u: another PostgreSQL port"; bad=1; fi ;;
      3) if grep -qE "^${u%.service}\.(service|timer|socket)\$" <<<"$1" || [ "$u" = "$U-api.service" ]; then fail "$WHY"; bad=1
         else echo "NOTE  $WHY; it is not on the list, and cannot start without that file"; fi ;;
      *) fail "$WHY"; bad=1 ;;
    esac
  done
  return $bad
}
right_database() {  # right_database <record> <list of units>: WHICH and why it is right; fails unless all of them open it
  WHICH=""
  services_open "$(sed 's/^enabled //' "$2")" || return 1
  seen || { fail "$WHY"; return 1; }
  if WHICH="$(databases right "$1" "$ENV_" "$OID" "${NAMES[@]}" <<<"$ANSWER")"; then ok "$DB_NAME ($OID) is the right database, and it is open: $WHICH"
  else fail "${WHICH//<cluster port>/$DB_PORT}"; return 1; fi
}
look() {  # changes nothing: what `stop` would find now
  local i list="" said
  [ ! -e "$RECORD" ] || fail "a stop is on record already: another one keeps what it wrote ($RECORD)"
  if per_unit is-enabled -- "${UNITS[@]}"; then
    for i in "${!UNITS[@]}"; do [ "${ANSWERS[$i]}" != enabled ] || list+="${UNITS[$i]}"$'\n'; done
  fi
  services_open "$list"
  for i in "${NAMES[@]}"; do [ "$i" = "$(databases name "$ENV_")" ] || fail "a service opens $i, and not the database of $ENV_"; done
  ask systemctl is-active "$U-api.service"
  i="${OUT:-unknown}"
  if ! server || ! seen; then fail "$WHY"
  elif said="$(databases look "$DB_NAME" "$DB_USER" "$i" <<<"$ANSWER")"; then ok "$said"
  else fail "$said"; fi
  code_is_fit || fail "$WHY"
  if [ $BAD -eq 0 ]; then echo "READY: a stop would know which database is in use, and every service opens that one"; exit 0; fi
  echo "NOT READY for a planned stop: see the FAIL lines above. In an emergency \`stop\` works all the same"
  exit 1
}
code_is_fit() {  # --code: only root can change it, and postgres can start the three steps with it; or WHY
  local step said
  [ -n "$CODE" ] || return 0
  said="$(databases code "$CODE" "$(id -u)" "${P:-/}")" || { WHY="--code: $said"; return 1; }
  for step in sessions obs_links links; do
    (cd "$CODE/backend" && ask_quietly sudo -u postgres "$CODE/venv/bin/python" -B -m "app.backup.$step" --help) ||
      { WHY="--code: postgres cannot start app.backup.$step in $CODE"; return 1; }
  done
  ok "$CODE holds the three steps"
}
no_open_access() {  # the three steps of the runbook once more, on the database that the API will open; they change nothing
  local step code="$HERE/../.." python="/opt/$U/current/venv/bin/python"
  [ -z "$CODE" ] || { code="$CODE"; python="$CODE/venv/bin/python"; }
  for step in sessions obs_links links; do
    (cd "$code/backend" && ask sudo -u postgres "$python" -B -m "app.backup.$step" \
      --dsn "host=/var/run/postgresql port=$DB_PORT dbname=$DB_NAME" --confirm-database "$DB_NAME" --check-only) ||
      fail "the database still has open access, or that cannot be checked: run the step app.backup.$step"
  done
}
locked_or() {  # locked_or <NOT DONE>: `check`, or end here
  check
  [ $BAD -eq 0 ] || { echo "$1: not stopped and locked as it must be; nothing was changed. Run '$SELF $ENV_ stop' first"; exit 1; }
}
restore() {
  local said sha at typed version cluster more oid again
  locked_or "NOT RESTORED"
  not_restored() { echo "NOT RESTORED: $1"; exit 1; }
  said="$(databases set "$HERE/../../backend" "$ENV_" "$SET")" || not_restored "$said; nothing was changed"
  { read -r sha; read -r at; } <<<"$said"
  echo "$SET: whole, sha256 $sha"
  sed 1,2d <<<"$said"
  server || not_restored "$WHY; nothing was changed"
  read -r version cluster more < <(pg_lsclusters -h | awk -v p="$DB_PORT" '$3 == p { print $1, $2 }' | xargs)
  [ -n "$cluster" ] && [ -z "$more" ] || not_restored "no single PostgreSQL cluster on port $DB_PORT; nothing was changed"
  # what came in after that time is lost: a person reads it here, and no program answers
  [ -t 0 ] || not_restored "a person must type the time of the set, and there is no terminal; nothing was changed"
  echo "To restore it, type the day and time at which it was made, as in 2001-02-03 04:05:"
  read -r typed || typed=""
  [ "$typed" = "$at" ] || not_restored "that is not the time of this set; nothing was changed"
  again="$(databases set "$HERE/../../backend" "$ENV_" "$SET")" && [ "${again%%$'\n'*}" = "$sha" ] ||
    not_restored "the set was changed while this waited for you; nothing was changed in PostgreSQL"
  seen || not_restored "$WHY; nothing was changed"
  # on disk before the first change: if this is interrupted, `start` accepts no database at all
  databases begin "$DATABASES" "$NEW" <<<"$ANSWER" || not_restored "nothing was changed"
  run bash "$HERE/../postgres/setup_cluster.sh" "$version" "$cluster" "$DB_PORT" "$NEW" < /dev/null || not_restored "$NEW was not made"
  seen || not_restored "$WHY"
  oid="$(databases made "$DATABASES" "$NEW" <<<"$ANSWER")" || not_restored "$oid"
  run sudo -u postgres "/usr/lib/postgresql/$version/bin/pg_restore" --exit-on-error --single-transaction \
    -h /var/run/postgresql -p "$DB_PORT" -d "$NEW" < "$SET.dump" ||
    not_restored "$NEW ($oid) is incomplete: close it, or drop it [APPROVAL], before the next attempt, which needs another name"
  check
  [ $BAD -eq 0 ] || not_restored "a unit was not locked or stopped any more; tell the owner"
  seen || not_restored "$WHY"
  oid="$(databases finish "$DATABASES" "$NEW" "$(basename "$SET")" "$sha" <<<"$ANSWER")" || not_restored "$oid; the record is not complete"
  ask cat "$DATABASES"
  echo "$NEW was made from $(basename "$SET"). The next steps must show the same number:"
  echo "RESTORED: $oid"
  exit 0
}
other_way() {  # give-up, or original <oid>
  local said
  locked_or "NOTHING DONE"
  server && seen || { echo "NOTHING DONE: $WHY"; exit 1; }
  said="$(databases "$MODE" "$DATABASES" ${OID:+"$OID"} <<<"$ANSWER")" || { echo "NOTHING DONE: $said"; exit 1; }
  [ -z "$said" ] || echo "NOTE  $said"
  ask cat "$DATABASES"
  if [ "$MODE" = give-up ]; then echo "GIVEN UP: \`start\` accepts the database that was in use at the stop again, and no other one"
  else echo "CHOSEN: \`start\` accepts $OID, once the three steps have exited 0 on it and its stored emails were started anew after this choice"; fi
  exit 0
}
connected_to_it() {  # 0: the API is connected to $OID and no service to another one; 1: not (yet) connected; 2: another one
  in_database postgres "SELECT DISTINCT format('%s %s', usename, datid) FROM pg_stat_activity WHERE usename LIKE 'hyperchat%' AND datid IS NOT NULL" ||
    return 1
  printf '%s\n' "$OUT" | sed 's/^/  /'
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
  [ ${#rest[@]} -gt 0 ] || [ ! -f "$RECORD" ] || { run mv -f "$RECORD" "$RECORD.last" && run mv -f "$DATABASES" "$DATABASES.last"; } || exit 1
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
  local list="$RECORD" known="$DATABASES"
  [ -f "$list" ] || list="$RECORD.last"
  [ -f "$known" ] || [ "$list" = "$RECORD" ] || known="$DATABASES.last"
  [ ! -e "$STOPPED" ] && [ ! -e "$MARK" ] && authorized "$list" || return 0
  echo "no stop since the last start: verifying it"
  lock_is off "${LOCKED[@]}"
  right_database "$known" "$list"  # not the three steps: by now visitors have signed in
  if [ $BAD -eq 0 ] && all_are active is-active "${V[@]}" "${API[@]}" && all_are enabled is-enabled "${V[@]}" "${A[@]}" &&
    healthy && connected_to_it; then finish; fi
  BAD=0
}

start() {  # the checks; then `unlocking` as a service of its own, which systemd cleans up after, whatever ends it
  local child since signal=1
  again
  locked_or "NOT STARTED"
  authorized "$RECORD" || { echo "NOT STARTED: no API unit is on the list of enabled units; nothing was changed"; exit 1; }
  [[ "$BASH $SELF" =~ ^/[A-Za-z0-9/._-]+\ /[A-Za-z0-9/._-]+$ ]] || fail "systemd could read the path $SELF in another way"
  code_is_fit || fail "$WHY"
  right_database "$DATABASES" "$RECORD" && [[ "$WHICH" != original* ]] && no_open_access
  [ $BAD -eq 0 ] || { echo "NOT STARTED: the services would not open the database $OID; nothing was changed"; exit 1; }
  since="$(stop_time)"
  local how=(systemd-run --unit="$SERVICE" --collect --wait --pipe -p RuntimeMaxSec=900 -p TimeoutStopSec=600
    -p "ExecStopPost=$BASH $SELF $ENV_ clean-up" "$BASH" "$SELF" "$ENV_" unlocking "$OID" "$since")
  exec 9>&-  # the service takes the lock
  trap 'signal=1; run systemctl stop "$SERVICE"' INT TERM HUP
  echo "+ ${how[*]}"
  "${how[@]}" < /dev/null &
  child=$!
  while [ $signal -eq 1 ]; do signal=0; wait "$child"; done  # a signal ends the first wait
  trap '' INT TERM HUP
  exec 9> "$DIR/lock" && flock -w 60 9 || { echo "NOT KNOWN whether $ENV_ was started: another run is at work"; exit 1; }
  again  # what counts is how it is now, not how the service ended; if it was started this ends here
  echo "how it is now:"
  check
  if [ $BAD -eq 0 ]; then echo "NOT STARTED: $ENV_ is locked and stopped"
  else echo "NOT STARTED, AND NOT LOCKED: see the FAIL lines above. Run '$SELF $ENV_ stop', and tell the owner"; fi
  exit 1
}

still_right() { right_database "$DATABASES" "$RECORD" || give_up "the services would not open the database $OID any more"; }
unlocking() {
  local try up=0
  locked_or "NOT STARTED"
  [ "$(stop_time)" = "$SINCE" ] || { echo "NOT STARTED: there was another stop meanwhile; nothing was changed"; exit 1; }
  authorized "$RECORD" && right_database "$DATABASES" "$RECORD" ||
    { echo "NOT STARTED: the services would not open the database $OID; nothing was changed"; exit 1; }
  # both on disk before the first lock goes: from here on the way back is closed, and an interrupted start is noticed
  databases opened "$DATABASES" && run touch "$MARK" && run sync "$MARK" "$DIR" ||
    { run rm -f "$MARK"; echo "NOT STARTED: cannot write to $DIR; nothing was unlocked"; exit 1; }

  trap 'give_up interrupted' INT TERM HUP
  still_right
  if [ ${#V[@]} -gt 0 ]; then
    unlock "${V[@]}"
    run systemctl start "${V[@]}" || give_up "start the verifier"
    all_are active is-active "${V[@]}" || give_up "the verifier is not active"
    still_right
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
  still_right
  unlock "${LOCKED[@]}"  # the others: still stopped and disabled
  run rm -f "$STOPPED" && run sync "$DIR" || give_up "close the stop"
  run rm -f "$MARK" && run sync "$DIR" || give_up "close the start"
  exit 0
}

if [ "$MODE" = unlocking ]; then
  SINCE="$4"
  # only inside the service that cleans up after it, and only if systemd has taken that over
  [ -n "${INVOCATION_ID:-}" ] && [ "$(systemctl show -p InvocationID --value "$SERVICE")" = "$INVOCATION_ID" ] &&
    [[ "$(systemctl show -p ExecStopPost "$SERVICE")" = *"$SELF $ENV_ clean-up"* ]] || refuse "only \`start\` runs this, as $SERVICE"
fi
if [ "$MODE" = clean-up ]; then  # after `unlocking`, however it ended; without the mark there is nothing to do
  [ -e "$MARK" ] || exit 0
  exec 9> "$DIR/lock" && flock -w 120 9 || { echo "NOT CLEANED UP: another run is at work. Run '$SELF $ENV_ stop'" >&2; exit 1; }
  [ -e "$MARK" ] || exit 0
  MODE=stop
  find_units
  give_up "it ended before it was complete"
fi
find_units
case "$MODE" in
  check | look) ;;  # they write nothing
  *) wait_for=(-n); [ "$MODE" != unlocking ] || wait_for=(-w 30)  # one at a time; `start` has just let go of it
     run install -d -m 700 "$DIR" && exec 9> "$DIR/lock" && flock "${wait_for[@]}" 9 || refuse "another run is at work, or $DIR cannot be written" ;;
esac
case "$MODE" in
  look) look ;;
  stop) stop; code_is_fit || echo "NOTE  $WHY" ;;
  check) check ;;
  start) start ;;
  unlocking) unlocking ;;
  restore) restore ;;
  give-up | original) other_way ;;
esac
if [ $BAD -eq 0 ]; then echo "LOCKED: $ENV_ is stopped, disabled and locked"; exit 0; fi
echo "NOT LOCKED: see the FAIL lines above; do not go on"
exit 1
