# shellcheck shell=bash
# The variables below are read by the scripts that source this file.
# shellcheck disable=SC2034
# hyperchat-maint-common.sh: shared by hyperchat-maint-lock, hyperchat-maint-jobwrap and hyperchat-maint-drain.
# Sourced, never run. Installed as /usr/local/lib/hyperchat-maint/hyperchat-maint-common.sh (deploy/maint/README.md).
#
# The host maintenance interlock (MAINTENANCE-INTERLOCKS-ANALYSIS-20261214, owner approval 2026-12-14):
#   /run/lock/hyperchat-maint.lock       root 0600: exclusive for maintenance, shared for the root-run scheduled jobs
#   /run/lock/hyperchat-maint-jobs.lock  root:hyperchat-maint 0640: shared for the jobs that run as a service user
#                                        (rates, cleanup); maintenance takes it exclusive AFTER the first lock
#   /run/hyperchat-maint/holder          who holds the exclusive lock (pid, start time, reason, since); root-written
#   /run/hyperchat-maint/allow/<unit>    the holder lets this unit run inside its lock (deadlock avoidance); root-written
#   /run/hyperchat-maint/alert/<unit>    details for hyperchat-maint-alert@<unit>.service (a systemd credential)
#   /var/lib/hyperchat-maint/            pause-and-drain state files (survive a reboot; carry the boot id)
#   /var/lib/hyperchat-maint/notrun/<unit>  a job stopped while it waited for the lock (a reboot): reported at boot
# Both lock files live on tmpfs: a reboot releases everything and leaves no stale state. The kernel releases a flock when
# every process holding an fd to it is gone, so a crashed or killed holder never leaves the lock held.
# The HYPERCHAT_MAINT_* variables exist for the tests (temporary paths, a fake systemctl, a non-root owner); production
# never sets them.

HCM_LOCK=${HYPERCHAT_MAINT_LOCK:-/run/lock/hyperchat-maint.lock}
HCM_JOBS_LOCK=${HYPERCHAT_MAINT_JOBS_LOCK:-/run/lock/hyperchat-maint-jobs.lock}
HCM_RUNDIR=${HYPERCHAT_MAINT_RUNDIR:-/run/hyperchat-maint}
HCM_STATEDIR=${HYPERCHAT_MAINT_STATEDIR:-/var/lib/hyperchat-maint}
HCM_GROUP=${HYPERCHAT_MAINT_GROUP:-hyperchat-maint}
HCM_OWNER_UID=${HYPERCHAT_MAINT_OWNER_UID:-0}
HCM_SYSTEMCTL=${HYPERCHAT_MAINT_SYSTEMCTL:-systemctl}
# the jobs that wait until the lock is free (timer and service share the name)
HCM_FOREVER=${HYPERCHAT_MAINT_FOREVER_TIMERS:-"hyperchat-dev-pgbackup hyperchat-pgbackup hyperchat-dev-offsite hyperchat-offsite apt-daily-upgrade"}
HCM_BUSCTL=${HYPERCHAT_MAINT_BUSCTL:-busctl}
HCM_ALERT_TEMPLATE=${HYPERCHAT_MAINT_ALERT_TEMPLATE:-hyperchat-maint-alert@}

# Exit statuses (sysexits.h where one fits). 73 is the job wrapper's "lock wait exhausted" (the job did not run; the
# unit fails loudly and its next scheduled run covers it); distinct from hyperchat-pgbackup's 75 (overlapping backup).
EX_USAGE=64
EX_BUSY=70      # maintenance refused: the lock was not free within the wait; nothing was changed
EX_REFUSED=71   # maintenance refused: unsafe lock file, not root, already paused, ...
EX_LOCKWAIT=73  # job wrapper: the shared lock was not granted within --wait (the job did not run; loud, never silent)

# hcm_notrun UNIT TEXT [KIND]: a persistent "this run did not happen" record for hyperchat-maint-boot-check (best effort: a
# sandbox without /var/lib/hyperchat-maint/notrun in ReadWritePaths cannot write it; the journal line is the fallback).
hcm_notrun() {
  local d="$HCM_STATEDIR/notrun" tmp
  [ -d "$d" ] && [ -w "$d" ] || return 1
  tmp=$(mktemp "$d/.$1.XXXXXX") || return 1
  { printf 'unit=%s\nkind=%s\nat=%s\ntext=%s\n' "$1" "${3:-notrun}" "$(hcm_now)" "$(hcm_safe_text "$2")"; } >"$tmp" && chmod 0644 "$tmp" && mv -f "$tmp" "$d/$1"
}

hcm_log() { printf '%s: %s\n' "${HCM_TAG:-hyperchat-maint}" "$*" >&2; }
hcm_die() { local rc=$1; shift; hcm_log "$*"; exit "$rc"; }

# hcm_seconds "30m" | "3h" | "90s" | "600" | "forever" -> seconds (forever -> 0, which the callers treat as unbounded).
hcm_seconds() {
  local n unit
  [ "$1" = forever ] && { echo 0; return 0; }
  [[ $1 =~ ^([0-9]{1,7})(s|m|h|)$ ]] || return 1
  n=${BASH_REMATCH[1]}; unit=${BASH_REMATCH[2]}
  case $unit in h) echo $((n * 3600)) ;; m) echo $((n * 60)) ;; *) echo "$n" ;; esac
}

hcm_now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

# hcm_proc_start PID -> the process start time (clock ticks since boot, /proc/PID/stat field 22), or failure when the
# process is gone. With the pid this identifies one process incarnation: a reused pid has another start time.
hcm_proc_start() {
  local stat rest
  stat=$(cat "/proc/$1/stat" 2>/dev/null) || return 1
  rest=${stat##*) }                      # everything after the command name, which may contain spaces and ')'
  # shellcheck disable=SC2086
  set -- $rest                           # the remaining fields are single tokens
  [ -n "${20:-}" ] && printf '%s\n' "${20}"  # field 22 of the line = field 20 after the two we cut off
}

# hcm_pid_matches PID START -> 0 when PID is alive and has start time START.
hcm_pid_matches() { [ "$(hcm_proc_start "$1" 2>/dev/null)" = "$2" ] && [ -n "$2" ]; }

# hcm_open_lock VAR PATH [rw]: opens PATH read-only (default) or read-write onto a new fd, stored in VAR, after checking
# that it is a regular file owned by HCM_OWNER_UID (root), not a symlink, not writable by group or other, and still the
# same inode as the path (nothing was swapped in between). Returns 2 when PATH does not exist, 1 when it is unsafe.
hcm_open_lock() {  # local names carry a prefix: the caller's VAR may be called "fd"
  local _hcm_var=$1 _hcm_path=$2 _hcm_mode=${3:-r} _hcm_fd _hcm_st _hcm_ftype _hcm_fuid _hcm_fmode _hcm_finode
  [ -e "$_hcm_path" ] || [ -L "$_hcm_path" ] || return 2
  [ -L "$_hcm_path" ] && { hcm_log "refusing $_hcm_path: it is a symlink"; return 1; }
  if [ "$_hcm_mode" = rw ]; then exec {_hcm_fd}<>"$_hcm_path" || return 1; else exec {_hcm_fd}<"$_hcm_path" || return 1; fi
  _hcm_st=$(stat -L -c '%F:%u:%a:%i' "/proc/self/fd/$_hcm_fd") || { exec {_hcm_fd}>&-; return 1; }
  IFS=: read -r _hcm_ftype _hcm_fuid _hcm_fmode _hcm_finode <<<"$_hcm_st"
  if [ "$_hcm_ftype" != "regular file" ] && [ "$_hcm_ftype" != "regular empty file" ]; then
    hcm_log "refusing $_hcm_path: not a regular file ($_hcm_ftype)"; exec {_hcm_fd}>&-; return 1
  fi
  if [ "$_hcm_fuid" != "$HCM_OWNER_UID" ]; then hcm_log "refusing $_hcm_path: owned by uid $_hcm_fuid, not $HCM_OWNER_UID"; exec {_hcm_fd}>&-; return 1; fi
  if (( (8#$_hcm_fmode & 8#022) != 0 )); then hcm_log "refusing $_hcm_path: mode $_hcm_fmode is writable by group or other"; exec {_hcm_fd}>&-; return 1; fi
  if [ "$(stat -c %i "$_hcm_path" 2>/dev/null)" != "$_hcm_finode" ]; then hcm_log "refusing $_hcm_path: it changed while opening"; exec {_hcm_fd}>&-; return 1; fi
  printf -v "$_hcm_var" '%s' "$_hcm_fd"
}

# hcm_lock_state FD -> free | shared | exclusive, from two non-blocking probes on FD (a probe that succeeds is released
# at once). /proc/locks is NOT used: it hides a lock whose acquiring process has exited, and `flock <fd>` acquires
# through a short-lived child, so every lock of this interlock would be invisible there.
hcm_lock_state() {
  if flock -x -n "$1" 2>/dev/null; then flock -u "$1"; echo free
  elif flock -s -n "$1" 2>/dev/null; then flock -u "$1"; echo shared
  else echo exclusive; fi
}

# hcm_exclusive_held FD -> 0 when a maintenance operation holds the exclusive lock on FD's file.
hcm_exclusive_held() { [ "$(hcm_lock_state "$1")" = exclusive ]; }

hcm_boot_id() { echo "${HYPERCHAT_MAINT_BOOT_ID:-$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown)}"; }

# hcm_host_state -> down (a shutdown or reboot is queued or under way) | up | unknown. `systemctl reboot` returns as soon as
# the reboot is queued, and logind may delay it for its inhibitors: PreparingForShutdown is already true then, while
# is-system-running says "stopping" only once the shutdown job exists. Late in a shutdown neither may answer: once "down" was
# seen (by anyone who can write the marker, which the reboot wipes with /run), "unknown" means down until somebody sees "up",
# for at most 30 minutes: no shutdown takes longer, and a host whose logind is broken must not refuse its backups for good.
# "up" needs both answers: logind that does not answer may be about to reboot the host while systemd still says "running".
hcm_host_state() {
  local s; s=$(hcm_ask_host_state)
  case $s in
    down) hcm_mark_down ;;
    up) rm -f "$HCM_RUNDIR/going-down" 2>/dev/null || true ;;
    *) if [ -n "$(find "$HCM_RUNDIR/going-down" -mmin -30 2>/dev/null)" ]; then s=down; fi ;;
  esac
  echo "$s"
}
# hcm_settled_host_state: the same, asking again for a few seconds while the answer is unknown (logind restarting)
hcm_settled_host_state() {
  local s i
  for i in 1 2 3; do s=$(hcm_host_state); [ "$s" = unknown ] && [ "$i" -lt 3 ] || break; sleep 1; done
  echo "$s"
}
hcm_mark_down() { { : >"$HCM_RUNDIR/going-down"; } 2>/dev/null || true; }
hcm_ask_host_state() {
  local preparing
  preparing=$(timeout 5 "$HCM_BUSCTL" get-property org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager PreparingForShutdown 2>/dev/null) || preparing=""
  if [ "$preparing" = "b true" ]; then echo down; return; fi
  case $(timeout 5 "$HCM_SYSTEMCTL" is-system-running 2>/dev/null) in
    stopping) echo down ;;
    running|degraded|starting|initializing|maintenance) if [ "$preparing" = "b false" ]; then echo up; else echo unknown; fi ;;
    *) echo unknown ;;
  esac
}

# hcm_set_aside_holder: renames a holder record of a previous boot, so that whoever reads (and then deletes) it never touches
# the record of a maintenance that starts meanwhile. Check and rename are one step under a lock on the state directory.
hcm_set_aside_holder() {
  ( flock -w 10 9 || true
    hs="$HCM_STATEDIR/holder.state"
    if [ -e "$hs" ] && ! grep -qx "boot_id=$(hcm_boot_id)" "$hs"; then mv -f "$hs" "$hs.unread-$(date +%s)-$BASHPID"; fi
  ) 9<"$HCM_STATEDIR"
}

# hcm_holder_ancestor -> prints "PID START" when this process descends from the live holder on record. The exported
# HYPERCHAT_MAINT_LOCK_PID does not survive `env -i` or sudo; the process tree does. A systemd-started unit descends from
# PID 1, so it never qualifies (its way in is the allow marker).
hcm_holder_ancestor() {
  local hp hs p=$$ stat
  hp=$(sed -n 's/^pid=//p' "$HCM_RUNDIR/holder" 2>/dev/null); hs=$(sed -n 's/^start=//p' "$HCM_RUNDIR/holder" 2>/dev/null)
  [ -n "$hp" ] && hcm_pid_matches "$hp" "$hs" || return 1
  while [ "$p" -gt 1 ]; do
    [ "$p" = "$hp" ] && { echo "$hp $hs"; return 0; }
    stat=$(cat "/proc/$p/stat" 2>/dev/null) || return 1
    read -r _ p _ <<<"${stat##*) }"   # state, parent pid
  done
  return 1
}

# hcm_holder_info -> prints the holder file (pid, start, since, reason) or nothing.
hcm_holder_info() { [ -r "$HCM_RUNDIR/holder" ] && cat "$HCM_RUNDIR/holder"; return 0; }

# hcm_safe_text TEXT -> TEXT reduced to the characters the notifiers allow, one line.
hcm_safe_text() { printf '%s' "$*" | tr -cd 'A-Za-z0-9 ._:@=()/,+[]-'; }

# hcm_alert INSTANCE KIND TEXT: writes the detail file for hyperchat-maint-alert@INSTANCE.service and starts that unit
# (no-block). When the file cannot be written (a sandbox without /run/hyperchat-maint/alert in ReadWritePaths, such as
# pgbackup's) it starts the instance KIND:INSTANCE instead: no file ever exists under that name, so the notifier words the
# alert from the name and can never repeat the text of an older file. A service user cannot start units: the text still
# goes to the journal (stderr) and the function returns 1. With HCM_ALERT_WAIT=1 the start is waited for, so 0 means sent. INSTANCE is a unit name, or drain-<name>.
hcm_alert() {
  local inst=$1 kind=$2 text=$3 f="$HCM_RUNDIR/alert/$1" tmp rc=0
  hcm_log "ALERT ($kind): $text"
  [ -d "$HCM_RUNDIR/alert" ] || install -d -m 0755 "$HCM_RUNDIR/alert" 2>/dev/null || true
  if [ -d "$HCM_RUNDIR/alert" ] && [ -w "$HCM_RUNDIR/alert" ]; then
    if tmp=$(mktemp "$HCM_RUNDIR/alert/.$inst.XXXXXX") &&
       { printf 'kind=%s\n' "$kind"; printf 'instance=%s\n' "$inst"; printf 'host=%s\n' "$(hostname)"
         printf 'at=%s\n' "$(hcm_now)"; printf 'text=%s\n' "$(hcm_safe_text "$text")"; } >"$tmp" &&
       chmod 0644 "$tmp" && mv -f "$tmp" "$f"; then :; else rm -f "${tmp:-}"; rc=1; fi
  else rc=1; fi
  [ $rc = 0 ] || inst="$kind:$inst"
  if [ "${HYPERCHAT_MAINT_NO_SYSTEMD:-0}" != 1 ]; then
    local nb=--no-block; [ "${HCM_ALERT_WAIT:-0}" = 1 ] && nb=--quiet
    "$HCM_SYSTEMCTL" start "$nb" "${HCM_ALERT_TEMPLATE}${inst}.service" 2>/dev/null || rc=1
  fi
  return $rc
}
