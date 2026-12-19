# shellcheck shell=bash
# shellcheck disable=SC2034
# Shared by the interlock test scripts (deploy/maint/tests/*.sh). Sourced. Linux only (flock, /proc).
# Every test runs the real scripts against temporary paths through the HYPERCHAT_MAINT_* variables, as the user
# running the tests (HYPERCHAT_MAINT_OWNER_UID is set to that uid), so no root is needed for the lock semantics; the
# permission test (perm_test.sh) and the live systemd test (live_systemd.sh) need root and skip without it.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MAINT=$(cd "$HERE/.." && pwd)
T=$(mktemp -d "${TMPDIR:-/tmp}/hcmaint-test.XXXXXX")
export HYPERCHAT_MAINT_LOCK="$T/lock/hyperchat-maint.lock"
export HYPERCHAT_MAINT_JOBS_LOCK="$T/lock/hyperchat-maint-jobs.lock"
export HYPERCHAT_MAINT_RUNDIR="$T/run"
export HYPERCHAT_MAINT_STATEDIR="$T/state"
export HYPERCHAT_MAINT_OWNER_UID; HYPERCHAT_MAINT_OWNER_UID=$(id -u)
export HYPERCHAT_MAINT_GROUP="hcmaint-test-no-such-group"
export HYPERCHAT_MAINT_NO_SYSTEMD=1          # hcm_alert writes the detail file and does not call systemctl
export HYPERCHAT_MAINT_SYSTEMCTL="$T/bin/systemctl"
export HYPERCHAT_MAINT_LIB="$MAINT/hyperchat-maint-common.sh"
export HYPERCHAT_MAINT_BOOT_TRIES=1 HYPERCHAT_MAINT_BOOT_PAUSE=0
export HYPERCHAT_MAINT_POLL=0.2 HYPERCHAT_MAINT_JOB_POLL=1
export SYSTEM_STATE="$T/system-state"; echo running >"$SYSTEM_STATE"      # what `systemctl is-system-running` answers
export HYPERCHAT_MAINT_BUSCTL="$T/bin/busctl"
mkdir -p "$T/lock" "$T/bin" "$T/run" "$T/state/notrun"
cat >"$T/bin/journalctl" <<'EOF'
#!/usr/bin/env bash
# FAKE_JOURNAL lines are "unit|message"; _SYSTEMD_UNIT=u selects that unit's, as the real field match does
[ -n "${FAKE_JOURNAL_FAIL:-}" ] && exit 1
one=0; case " $* " in *" -n 1 "*) one=1 ;; esac; [ $one = 1 ] && exec > >(head -n 1)
u=""; for a in "$@"; do case $a in _SYSTEMD_UNIT=*) u=${a#*=} ;; esac; done
[ -n "${FAKE_JOURNAL_BIG:-}" ] && { yes "some long journal line of the job itself, repeated" | head -c "$FAKE_JOURNAL_BIG"; exit 0; }
[ -n "${FAKE_JOURNAL:-}" ] || { [ -n "$u" ] || echo "Started Session 1 of user ubuntu."; exit 0; }
if [ -n "$u" ]; then sed -n "s/^$u|//p" "$FAKE_JOURNAL"; else sed 's/^[^|]*|//' "$FAKE_JOURNAL"; fi
EOF
chmod +x "$T/bin/journalctl"
export HYPERCHAT_MAINT_JOURNALCTL="$T/bin/journalctl"
LOCK=$MAINT/hyperchat-maint-lock; WRAP=$MAINT/hyperchat-maint-jobwrap; DRAIN=$MAINT/hyperchat-maint-drain; NOTIFY=$MAINT/hyperchat-maint-notify
PASS=0; FAIL=0
cleanup_all() { pkill -P $$ 2>/dev/null || true; rm -rf "$T"; }
trap cleanup_all EXIT

ok()   { PASS=$((PASS + 1)); echo "  ok   $*"; }
fail() { FAIL=$((FAIL + 1)); echo "  FAIL $*" >&2; }
check() { # check DESCRIPTION COMMAND...: pass when COMMAND succeeds
  local d=$1; shift; if "$@"; then ok "$d"; else fail "$d"; fi
}
expect_rc() { # expect_rc DESCRIPTION EXPECTED ACTUAL
  if [ "$2" = "$3" ]; then ok "$1 (exit $3)"; else fail "$1: expected exit $2, got $3"; fi
}
wait_for() { # wait_for SECONDS COMMAND...: until COMMAND succeeds
  local n=$(( $1 * 10 )); shift
  while ! "$@"; do n=$((n - 1)); [ "$n" -gt 0 ] || return 1; sleep 0.1; done
}
lock_state() {  # lock_state LOCKFILE -> free|shared|exclusive, by non-blocking probes, independent of the scripts under test
  local fd
  exec {fd}<"$1" || { echo missing; return; }
  if flock -x -n "$fd"; then echo free; elif flock -s -n "$fd"; then echo shared; else echo exclusive; fi
  exec {fd}>&-
}
exclusive_held() { [ "$(lock_state "$1")" = exclusive ]; }
shared_count() {  # processes (other than this shell) holding LOCKFILE open: the jobs, which inherit the wrapper's fd
  find /proc/[0-9]*/fd -maxdepth 1 -lname "$1" 2>/dev/null | grep -vc "^/proc/$$/" || true
}
printf '#!/bin/sh\n[ "$1" = is-system-running ] && cat "$SYSTEM_STATE"\nexit 0\n' >"$T/bin/systemctl"
printf '#!/bin/sh\n[ -e "%s" ] && exit 1\n[ -e "%s" ] && echo "b true" || echo "b false"\n' "$T/busctl-fails" "$T/preparing" >"$T/bin/busctl"
# as-unit CMD...: runs CMD as systemd would start it: no inherited holder environment, not a descendant of the holder
cat >"$T/bin/as-unit" <<'EOF'
#!/usr/bin/env bash
rc=$(mktemp)
( setsid env -u HYPERCHAT_MAINT_LOCK_PID -u HYPERCHAT_MAINT_LOCK_START bash -c 'f=$1; shift; "$@"; echo $? >"$f"' _ "$rc" "$@" & )
until [ -s "$rc" ]; do sleep 0.1; done
r=$(cat "$rc"); rm -f "$rc"; exit "$r"
EOF
chmod +x "$T/bin/systemctl" "$T/bin/busctl" "$T/bin/as-unit"
end_boot_under_lock() {  # end_boot_under_lock REASON: a REAL `run` that an orderly shutdown ends (SIGTERM); leaves its record
  HYPERCHAT_MAINT_BOOT_ID=the-boot-before "$LOCK" run --reason "$1" -- sleep 33 2>/dev/null & local h=$!
  wait_for 5 test -s "$HYPERCHAT_MAINT_STATEDIR/holder.state"; echo stopping >"$SYSTEM_STATE"
  kill -TERM "$h"; wait "$h" 2>/dev/null; echo running >"$SYSTEM_STATE"
}
not() { ! "$@"; }
shared_at_least() { [ "$(shared_count "$1")" -ge "$2" ]; }
summary() { echo "$(basename "$0"): $PASS passed, $FAIL failed"; [ "$FAIL" = 0 ]; }
