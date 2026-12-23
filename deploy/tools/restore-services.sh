#!/usr/bin/env bash
# Keeps one environment's services down and locked during a database restore, and starts the API again afterwards
# (docs/backup-recovery.md, "Database corruption" and "VPS failure"). Run as root from a checkout of the release.
#
#   bash deploy/tools/restore-services.sh dev|prod stop    [APPROVAL] lock the API's units, stop and disable every unit
#                                                          that opens the database, write down what was enabled, check
#   bash deploy/tools/restore-services.sh dev|prod check   changes nothing; exit 0 only while all of that holds.
#                                                          Put it in front of every restore command: `... check && ...`
#   bash deploy/tools/restore-services.sh dev|prod start   [APPROVAL] verifier, unlock, API, database health, and only then
#                                                          enable them; if one of these fails, lock and stop all again
#
# Exit 0 = everything holds, 1 = something does not (do not go on), 2 = refused, nothing was changed (usage, not root, an
# unknown listener). Every command it runs is printed with its result. No network: it asks systemd, the journal and the
# API's own socket on this host. HYPERCHAT_RESTORE_PREFIX exists only for tests/test_deploy_restore_services.py.
set -uo pipefail

usage() { echo "usage: $0 dev|prod stop|check|start" >&2; exit 2; }
refuse() { echo "REFUSED: $*; nothing was changed" >&2; exit 2; }
[ $# -eq 2 ] || usage
case "$1" in
  dev)  ENV_=dev;  U=hyperchat;      PORT=8000 ;;
  prod) ENV_=prod; U=hyperchat-prod; PORT=8001 ;;
  *) usage ;;
esac
MODE="$2"
case "$MODE" in stop | check | start) ;; *) usage ;; esac
P="${HYPERCHAT_RESTORE_PREFIX:-}"
[ "$(id -u)" -eq 0 ] || [ -n "$P" ] || refuse "run it as root"

HERE="$(cd "$(dirname "$0")" && pwd)"
SOCK="/run/$U-api.sock"
STATE="$P/var/lib/hyperchat-restore/$ENV_.state"  # unit names and times only
ASSERTION="AssertPathExists=/nonexistent/database-restore"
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
ask() { echo "+ $*"; OUT="$("$@")"; local rc=$?; [ -z "$OUT" ] || printf '%s\n' "$OUT" | sed 's/^/  /'; echo "  exit $rc"; return $rc; }
ask_quietly() { echo "+ $*"; OUT="$("$@")"; local rc=$?; echo "  exit $rc"; return $rc; }  # long output: the caller shows what counts

# One answer per unit, in order, in ANSWERS. A missing answer is a failure, never "fine".
per_unit() {  # per_unit <systemctl arguments> -- <units>
  local args=() i
  while [ "$1" != -- ]; do args+=("$1"); shift; done; shift
  ask_quietly systemctl "${args[@]}" "$@"
  mapfile -t ANSWERS < <(printf '%s\n' "$OUT" | grep -v '^$')
  [ "${#ANSWERS[@]}" -eq $# ] || { fail "systemctl ${args[*]} did not answer for each of the $# units"; return 1; }
  for i in "${!ANSWERS[@]}"; do echo "  ${ANSWERS[$i]}  $1"; shift; done
}

find_units() {  # UNITS: the installed ones; API: the API's own units, by its listener
  local i text
  per_unit show -p LoadState --value -- "${ALL[@]}" || refuse "cannot read which units are installed"
  UNITS=()
  for i in "${!ALL[@]}"; do [ "${ANSWERS[$i]}" = not-found ] || UNITS+=("${ALL[$i]}"); done
  local socket="${ANSWERS[0]}" service="${ANSWERS[1]}"
  [ "$service" = loaded ] || refuse "$U-api.service is '$service'"
  ask_quietly systemctl cat "$U-api.service" || refuse "cannot read $U-api.service"
  text="$(grep -v '^[[:space:]]*#' <<<"$OUT")"
  if [ "$socket" = loaded ] && grep -qE -- '--fd 3( |$)' <<<"$text"; then
    ask_quietly systemctl cat "$U-api.socket" || refuse "cannot read $U-api.socket"
    grep -qxF "ListenStream=$SOCK" <<<"$OUT" || refuse "$U-api.socket does not listen on $SOCK"
    API=("$U-api.socket" "$U-api.service"); LISTENER=socket
  elif [ "$socket" = not-found ] && grep -qE -- "--port $PORT( |\$)" <<<"$text"; then
    API=("$U-api.service"); LISTENER=port
  else
    refuse "unknown listener: the API is neither on $SOCK (--fd 3) nor on --port $PORT without a socket unit"
  fi
  echo "API units: ${API[*]} (listener: $LISTENER)"
}

# The lock counts only as systemd has it: `systemctl cat` shows a drop-in once it is loaded.
lock_is() {  # lock_is on|off
  local u n want
  [ "$1" = on ] && want=1 || want=0
  for u in "${API[@]}"; do
    if ! ask_quietly systemctl cat "$u"; then fail "cannot read $u"; continue; fi
    n="$(grep -cxF "$ASSERTION" <<<"$OUT")"
    if [ "$n" = "$want" ]; then ok "$u: lock $1"; else fail "$u: lock is not $1 (loaded lock lines: $n)"; fi
  done
  per_unit show -p NeedDaemonReload --value -- "${API[@]}" || return
  for n in "${ANSWERS[@]}"; do [ "$n" = no ] || fail "systemd asks for a daemon-reload"; done
}

recorded() { [ -f "$STATE" ] && sed -n "s/^$1 //p" "$STATE"; }
is_recorded() { recorded "$1" | grep -qxF "$2"; }
save_state() {  # stdin -> the state file, whole or not at all
  echo "+ write $STATE"
  install -d -m 700 "$(dirname "$STATE")" && (umask 077 && cat > "$STATE.new") && mv -f "$STATE.new" "$STATE"
}

starts_since() {  # the API's starts since <epoch>, in STARTS
  ask_quietly journalctl -q --no-pager -o cat -u "$U-api.service" -u "$U-api.socket" --since "@$1" || return 1
  STARTS="$(grep -E '^(Starting|Started|Listening on) ' <<<"$OUT")"
  [ -z "$STARTS" ] || printf '%s\n' "$STARTS" | sed 's/^/  /'
}

check() {  # changes nothing; adds to BAD
  local i since oldest
  lock_is on
  if per_unit is-active -- "${UNITS[@]}"; then
    for i in "${!UNITS[@]}"; do
      case "${ANSWERS[$i]}" in
        inactive) ;;
        failed) is_recorded failed "${UNITS[$i]}" || fail "${UNITS[$i]} is failed, and was not at the stop" ;;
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
  since="$(recorded stopped)"
  if ! [[ "$since" =~ ^[0-9]+$ ]]; then
    fail "no stop is recorded in $STATE: run '$0 $ENV_ stop' first"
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

stop() {  # lock, stop, disable, record; goes on after a failed step, because the next one still helps; returns by BAD
  local i u before earlier
  BAD=0
  before="$(recorded enabled)"  # a second stop keeps what the first one found
  if per_unit is-enabled -- "${UNITS[@]}"; then
    for i in "${!UNITS[@]}"; do
      case "${ANSWERS[$i]}" in enabled | enabled-runtime) before+=$'\n'"${UNITS[$i]}" ;; esac
    done
  fi
  before="$(printf '%s\n' "$before" | grep -v '^$' | sort -u)"
  echo "enabled before the stop: $(echo $before)"
  earlier="$(recorded stopped)"
  if [ -n "$earlier" ] && starts_since "$earlier" && [ -n "$STARTS" ]; then
    echo "NOTE  the API was started after the earlier stop (lines above): tell the owner before going on"
  fi
  printf '%s\n' "$before" | sed '/^$/d; s/^/enabled /' | save_state || fail "cannot write $STATE: keep the list above"
  for u in "${API[@]}"; do
    run install -d -m 755 "$P/etc/systemd/system/$u.d" || fail "no lock directory for $u"
    echo "+ write $P/etc/systemd/system/$u.d/restore-lock.conf"
    printf '[Unit]\n%s\n' "$ASSERTION" > "$P/etc/systemd/system/$u.d/restore-lock.conf" || fail "no lock file for $u"
  done
  run systemctl daemon-reload || fail "daemon-reload"
  run systemctl stop "${UNITS[@]}" || fail "systemctl stop"
  run systemctl disable "${UNITS[@]}" || fail "systemctl disable"
  sleep 1  # the time is in whole seconds: a start before the stop is not one after it
  before="$(printf '%s\n' "$before" | sed '/^$/d; s/^/enabled /'; echo "stopped $(date +%s)")"
  if per_unit is-active -- "${UNITS[@]}"; then
    for i in "${!UNITS[@]}"; do [ "${ANSWERS[$i]}" != failed ] || before+=$'\n'"failed ${UNITS[$i]}"; done
  fi
  printf '%s\n' "$before" | save_state || fail "cannot write $STATE"
  check
  return $BAD
}

give_up() {  # give_up <what failed>: back to locked and stopped
  trap '' INT TERM HUP
  echo "START FAILED: $1. Locking and stopping again."
  if stop; then echo "NOT STARTED: $ENV_ is locked and stopped again"
  else echo "NOT STARTED, AND NOT LOCKED: see the FAIL lines above. Do not go on; tell the owner"; fi
  exit 1
}

all_are() {  # all_are <answer> <question> <units>
  local want="$1" question="$2" a; shift 2
  per_unit "$question" -- "$@" || return 1
  for a in "${ANSWERS[@]}"; do [ "$a" = "$want" ] || return 1; done
}

healthy() {
  if [ "$LISTENER" = socket ]; then
    ask curl -fsS --noproxy '*' --max-time 5 --unix-socket "$P$SOCK" http://localhost/health
  else
    ask curl -fsS --noproxy '*' --max-time 5 "http://127.0.0.1:$PORT/health"
  fi && python3 -I -B "$HERE/api_socket_health.py" ready "$OUT"
}

start() {
  local u verifier=() try up=0
  check
  [ $BAD -eq 0 ] || { echo "NOT STARTED: the environment is not locked and stopped as it must be; nothing was changed"; exit 1; }
  trap 'give_up interrupted' INT TERM HUP
  for u in "${UNITS[@]}"; do  # those that were enabled; on a new server nothing was, so the installed ones
    [[ " ${VERIFIER[*]} " != *" $u "* ]] || { [ -n "$(recorded enabled)" ] && ! is_recorded enabled "$u"; } || verifier+=("$u")
  done
  if [ ${#verifier[@]} -gt 0 ]; then
    run systemctl start "${verifier[@]}" || give_up "start the verifier"
    all_are active is-active "${verifier[@]}" || give_up "the verifier is not active"
  fi
  for u in "${API[@]}"; do run rm -f "$P/etc/systemd/system/$u.d/restore-lock.conf" || give_up "remove the lock"; done
  run systemctl daemon-reload || give_up "daemon-reload"
  lock_is off
  [ $BAD -eq 0 ] || give_up "the lock is not off"
  run systemctl start "${API[@]}" || give_up "start the API"
  for try in 1 2 3 4 5 6 7 8 9 10; do
    echo "health, attempt $try of 10"
    if healthy && all_are active is-active "${API[@]}"; then up=1; break; fi
    sleep 1
  done
  [ $up -eq 1 ] || give_up "the API or its database is not healthy"
  run systemctl enable "${API[@]}" "${verifier[@]}" || give_up "enable the units"
  all_are enabled is-enabled "${API[@]}" "${verifier[@]}" || give_up "the units are not enabled"
  trap - INT TERM HUP
  echo "STARTED: $ENV_ API active, its database healthy, units enabled"
  echo "Still down, and enabled before the stop. Start them one at a time in this order, as the runbook's start step says:"
  for u in "${LATER[@]}"; do
    is_recorded enabled "$u" || continue
    [ "$u" != "$U-cleanup.timer" ] || echo "  (first HYPERCHAT_MEDIA_CLEANUP_HOLD=true in the environment file)"
    echo "  systemctl enable --now $u"
  done
  run mv -f "$STATE" "$STATE.last"
  exit 0
}

find_units
case "$MODE" in
  stop) stop ;;
  check) check ;;
  start) start ;;
esac
if [ $BAD -eq 0 ]; then echo "LOCKED: $ENV_ is stopped, disabled and locked"; exit 0; fi
echo "NOT LOCKED: see the FAIL lines above; do not go on"
exit 1
