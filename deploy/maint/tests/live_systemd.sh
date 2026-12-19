#!/usr/bin/env bash
# The interlock under a REAL systemd, as root, on a throwaway host (a CI runner, a WSL distribution, a container with
# systemd): never on a HyperChat host. Temporary units under /run/systemd/system carry the real sandbox directives of the
# backup and off-site units and run the repository's scripts against a temporary tmpfs directory under /run.
#
# What it proves (requirements 2-5, 7 of the owner's list):
#   L1  a job unit runs through the wrapper under ProtectSystem=strict, PrivateTmp, NoNewPrivileges, empty capabilities;
#   L2  a job due while maintenance holds the lock waits (activating), alerts through the alert template unit, exits 73
#       when the wait is exhausted so the unit fails LOUDLY (its OnFailure= fires with status 73, measured), and runs
#       when started again after the lock is released: delayed, never silently skipped. (systemd 255, Ubuntu 24.04,
#       refuses RestartForceExitStatus= on Type=oneshot units, so the wait itself is the retry: measured on the CI runner.)
#   L3  deadlock avoidance through `systemctl start`: a holder that allows the unit runs it inside its lock and the start
#       returns before the wait would (allow marker read from inside the sandbox, holder pid checked, lock probed);
#   L4  a DynamicUser job in the hyperchat-maint group takes the jobs lock, and cannot open the root lock;
#   L5  the tmpfiles.d file creates the files with the documented owners and modes; /run/lock is tmpfs;
#   L6  systemd-analyze verify accepts the shipped drop-ins on top of the repository's units (the scripts are installed
#       into /usr/local/sbin and /usr/local/lib/hyperchat-maint for the duration of the test, then removed).
# Run: sudo bash deploy/maint/tests/live_systemd.sh      (backend/tests/maint runs it when sudo -n works)
set -uo pipefail
[ "$(id -u)" = 0 ] || { echo "live_systemd.sh: must run as root"; exit 2; }
[ -d /run/systemd/system ] && systemctl is-system-running >/dev/null 2>&1 || [ "$(systemctl is-system-running 2>/dev/null)" = degraded ] || { echo "live_systemd.sh: systemd is not running here"; exit 2; }
if [ -e /usr/local/sbin/hyperchat-pgbackup ] || [ -e /etc/hyperchat ] || [ -e /usr/local/sbin/hyperchat-maint-lock ]; then
  echo "live_systemd.sh: REFUSING: this looks like a HyperChat host or one with the interlock installed"; exit 2
fi
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd); MAINT=$(cd "$HERE/.." && pwd); REPO=$(cd "$MAINT/../.." && pwd)
R=/run/hcmaint-test.$$; mkdir -p "$R/lock" "$R/run/allow" "$R/run/alert" "$R/state/notrun"; install -d -m 1777 "$R/marks"
# The scripts are copied onto tmpfs (a checkout under /home is unreadable to a unit with ProtectHome=yes, as on the CI
# runner) and always run through bash: /run is mounted noexec on Ubuntu hosts and runners.
MB="$R/bin"; install -d -m 0755 "$MB"
install -m 0755 "$MAINT/hyperchat-maint-lock" "$MAINT/hyperchat-maint-jobwrap" "$MAINT/hyperchat-maint-drain" "$MAINT/hyperchat-maint-notify" "$MB/"
install -m 0644 "$MAINT/hyperchat-maint-common.sh" "$MB/"
G=hcmaint-test-$$
export HYPERCHAT_MAINT_LOCK="$R/lock/hyperchat-maint.lock" HYPERCHAT_MAINT_JOBS_LOCK="$R/lock/hyperchat-maint-jobs.lock"
export HYPERCHAT_MAINT_RUNDIR="$R/run" HYPERCHAT_MAINT_STATEDIR="$R/state" HYPERCHAT_MAINT_GROUP="$G"
export HYPERCHAT_MAINT_ALERT_TEMPLATE="hcmaint-test-alert@" HYPERCHAT_MAINT_LIB="$MB/hyperchat-maint-common.sh"
ENVLINES="Environment=HYPERCHAT_MAINT_LOCK=$HYPERCHAT_MAINT_LOCK HYPERCHAT_MAINT_JOBS_LOCK=$HYPERCHAT_MAINT_JOBS_LOCK HYPERCHAT_MAINT_RUNDIR=$HYPERCHAT_MAINT_RUNDIR HYPERCHAT_MAINT_GROUP=$G HYPERCHAT_MAINT_ALERT_TEMPLATE=hcmaint-test-alert@ HYPERCHAT_MAINT_LIB=$HYPERCHAT_MAINT_LIB"
UNITS=(hcmaint-test-pg.service hcmaint-test-pers.timer hcmaint-test-pers.service hcmaint-test-job.service hcmaint-test-tight.service hcmaint-test-user.service hcmaint-test-userroot.service hcmaint-test-onfailure.service hcmaint-test-alert@.service hcmaint-test-pgb.service hyperchat-hcmaint-test-worker-stubborn.service hyperchat-hcmaint-test-worker-nice.service)
PASS=0; FAIL=0
ok() { PASS=$((PASS + 1)); echo "  ok   $*"; }
fail() { FAIL=$((FAIL + 1)); echo "  FAIL $*" >&2; }
check() { local d=$1; shift; if "$@"; then ok "$d"; else fail "$d"; fi; }
not_in() { ! grep -q "$1" "$2"; }
expect() { if [ "$2" = "$3" ]; then ok "$1 ($3)"; else fail "$1: expected '$2', got '$3'"; fi; }
wait_for() { local n=$(( $1 * 10 )); shift; while ! "$@"; do n=$((n - 1)); [ "$n" -gt 0 ] || return 1; sleep 0.1; done; }
substate() { systemctl show -p SubState --value "$1"; }
result() { systemctl show -p Result --value "$1"; }
status_of() { systemctl show -p ExecMainStatus --value "$1"; }
INSTALLED=0
IC=0
drop_install_check() {  # everything L8 put at real paths (this host had no interlock: checked at the start)
  [ "$IC" = 1 ] || return 0
  systemctl disable -q hyperchat-maint-boot-check.service 2>/dev/null
  rm -rf /etc/systemd/system/hcmaint-test-ic.service /etc/systemd/system/hcmaint-test-ic.service.d /etc/systemd/system/hyperchat-maint-alert@.service /etc/systemd/system/hyperchat-maint-boot-check.service \
    /etc/tmpfiles.d/hyperchat-maint.conf /usr/local/sbin/hyperchat-maint-install-check /usr/local/sbin/hyperchat-pgbackup /run/hyperchat-maint /var/lib/hyperchat-maint /run/lock/hyperchat-maint.lock /run/lock/hyperchat-maint-jobs.lock
  systemctl daemon-reload; userdel hcmaint-test-ic 2>/dev/null; groupdel hyperchat-maint 2>/dev/null; IC=0
}
cleanup() {
  set +e; drop_install_check
  pkill -f "hcmaint-test-holder" 2>/dev/null
  for u in "${UNITS[@]}"; do systemctl stop "$u" 2>/dev/null; systemctl reset-failed "$u" 2>/dev/null; done
  systemctl stop 'hcmaint-test-alert@*' 2>/dev/null
  rm -rf /run/systemd/system/hcmaint-test-*; rm -f /usr/local/sbin/hcmaint-test-systemctl; systemctl daemon-reload
  if [ "$INSTALLED" = 1 ]; then rm -f /usr/local/sbin/hyperchat-maint-lock /usr/local/sbin/hyperchat-maint-jobwrap /usr/local/sbin/hyperchat-maint-drain /usr/local/sbin/hyperchat-maint-notify; rm -rf /usr/local/lib/hyperchat-maint; fi
  groupdel "$G" 2>/dev/null
  rm -rf "$R"
}
trap cleanup EXIT
groupadd "$G" || { echo "cannot create test group"; exit 2; }
# the scripts also go to their real paths for the duration of the test (the backup script execs /usr/local/sbin/hyperchat-maint-jobwrap; L6 verifies the drop-ins)
install -d /usr/local/lib/hyperchat-maint
install -m 0755 "$MAINT/hyperchat-maint-lock" "$MAINT/hyperchat-maint-jobwrap" "$MAINT/hyperchat-maint-drain" "$MAINT/hyperchat-maint-notify" /usr/local/sbin/
install -m 0644 "$MAINT/hyperchat-maint-common.sh" /usr/local/lib/hyperchat-maint/; INSTALLED=1
install -m 0755 "$REPO/deploy/backup/hyperchat-pgbackup.sh" "$MB/hyperchat-pgbackup"

common_sandbox="NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictNamespaces=yes
RestrictSUIDSGID=yes
LockPersonality=yes
SystemCallArchitectures=native
UMask=0077"
# L1/L2/L3 unit: the backup unit's own directives (root, strict, PrivateTmp) plus the drop-in's additions.
cat >/run/systemd/system/hcmaint-test-job.service <<EOF
[Unit]
Description=interlock live test: a root job behind the wrapper
StartLimitIntervalSec=0
OnFailure=hcmaint-test-onfailure.service
[Service]
Type=oneshot
$ENVLINES
ExecStart=/usr/bin/bash $MB/hyperchat-maint-jobwrap --unit %n --wait 4 --alert-every 2 -- /usr/bin/bash -c 'date +%%s >>$R/marks/job; sleep 1'
Nice=10
ReadWritePaths=$R/marks $R/run/alert
$common_sandbox
EOF
# the off-site unit's directives: empty capability set, address families restricted, state directory
cat >/run/systemd/system/hcmaint-test-tight.service <<EOF
[Unit]
Description=interlock live test: the tightest existing sandbox (off-site) behind the wrapper
[Service]
Type=oneshot
$ENVLINES
ExecStart=/usr/bin/bash $MB/hyperchat-maint-jobwrap --unit %n --wait 4 -- /usr/bin/bash -c 'date +%%s >>$R/marks/tight'
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
CapabilityBoundingSet=
AmbientCapabilities=
ReadWritePaths=$R/marks $R/run/alert
$common_sandbox
EOF
# a service-user job (rates, cleanup): DynamicUser plus the jobs group
cat >/run/systemd/system/hcmaint-test-user.service <<EOF
[Unit]
Description=interlock live test: a service-user job on the jobs lock
[Service]
Type=oneshot
$ENVLINES
DynamicUser=yes
SupplementaryGroups=$G
ExecStart=/usr/bin/bash $MB/hyperchat-maint-jobwrap --unit %n --class user --wait 3 -- /usr/bin/bash -c 'id -u >$R/marks/user'
ReadWritePaths=$R/marks
CapabilityBoundingSet=
$common_sandbox
EOF
cat >/run/systemd/system/hcmaint-test-userroot.service <<EOF
[Unit]
Description=interlock live test: a service user must not be able to use the root lock
[Service]
Type=oneshot
$ENVLINES
DynamicUser=yes
SupplementaryGroups=$G
ExecStart=/usr/bin/bash $MB/hyperchat-maint-jobwrap --unit %n --class root --wait 3 -- /usr/bin/bash -c 'touch $R/marks/userroot'
ReadWritePaths=$R/marks
CapabilityBoundingSet=
$common_sandbox
EOF
# the backup unit's own directives around the real backup script (self-wrap; no detail file can be written here)
cat >/run/systemd/system/hcmaint-test-pgb.service <<UNIT
[Unit]
Description=interlock live test: hyperchat-pgbackup.sh under its unit's sandbox, self-wrapped
[Service]
Type=oneshot
$ENVLINES
Environment=HYPERCHAT_BACKUP_ENV=dev HYPERCHAT_BACKUP_RUN_AS= HYPERCHAT_BACKUP_DIR=$R/marks/pgb HYPERCHAT_BACKUP_WITNESS= HYPERCHAT_BACKUP_PG_BIN=/nonexistent
ExecStart=/usr/bin/bash $MB/hyperchat-pgbackup
Nice=10
IOSchedulingClass=idle
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=$R/marks
PrivateTmp=yes
ProtectHome=yes
UNIT
# workers: Type=exec, Restart=always like hyperchat-worker; one ignores SIGTERM, one honours it
for w in stubborn nice; do
  if [ $w = stubborn ]; then cmd="trap '"'"''"'"' TERM; sleep 300"; else cmd="sleep 300"; fi
  cat >"/run/systemd/system/hyperchat-hcmaint-test-worker-$w.service" <<UNIT
[Unit]
Description=interlock live test: a $w worker
[Service]
Type=exec
ExecStart=/usr/bin/bash -c "$cmd"
Restart=always
RestartSec=3
TimeoutStopSec=5
UNIT
done
cat >/run/systemd/system/hcmaint-test-onfailure.service <<EOF
[Unit]
Description=interlock live test: records that OnFailure= fired
[Service]
Type=oneshot
ExecStart=/usr/bin/bash -c 'echo "\$MONITOR_UNIT \$MONITOR_EXIT_STATUS" >>$R/marks/onfailure'
EOF
# the real alert template, pointed at the test paths; the webhook stays "not configured", so the notifier renders
# the message into the journal and exits 1 ("alert NOT sent"): that line is the proof of the chain.
sed -e "s|LoadCredential=detail.txt:/run/hyperchat-maint/alert/%i|LoadCredential=detail.txt:$R/run/alert/%i|" \
    -e "s|ExecStart=/usr/local/sbin/hyperchat-maint-notify|ExecStart=/usr/bin/bash $MB/hyperchat-maint-notify|" \
    -e "s|^InaccessiblePaths=.*|InaccessiblePaths=-/etc/hyperchat -/etc/hyperchat-backup|" \
    "$MAINT/hyperchat-maint-alert@.service" >/run/systemd/system/hcmaint-test-alert@.service
systemctl daemon-reload

echo "# L5. tmpfiles.d creates the files with the documented owners and modes; /run/lock is tmpfs"
expect "/run/lock is tmpfs" tmpfs "$(stat -f -c %T /run/lock)"
sed -e "s|/run/hyperchat-maint|$R/run|g" -e "s|/run/lock/|$R/lock/|g" -e "s|/var/lib/hyperchat-maint|$R/state|" -e "s| hyperchat-maint | $G |" \
    "$MAINT/tmpfiles.d/hyperchat-maint.conf" >"$R/tmpfiles.conf"
systemd-tmpfiles --create "$R/tmpfiles.conf"; expect "systemd-tmpfiles --create" 0 $?
expect "root lock root:root 0600" "root root 600" "$(stat -c '%U %G %a' "$HYPERCHAT_MAINT_LOCK")"
expect "jobs lock root:$G 0640" "root $G 640" "$(stat -c '%U %G %a' "$HYPERCHAT_MAINT_JOBS_LOCK")"
expect "run dir 0755 root" "root root 755" "$(stat -c '%U %G %a' "$HYPERCHAT_MAINT_RUNDIR")"
expect "state dir 0700 root" "root root 700" "$(stat -c '%U %G %a' "$HYPERCHAT_MAINT_STATEDIR")"

echo "# L1. a sandboxed root job runs through the wrapper"
systemctl start hcmaint-test-job.service; expect "start returns success" 0 $?
expect "job ran once" 1 "$(wc -l <"$R/marks/job" 2>/dev/null || echo 0)"
expect "Result=success" success "$(result hcmaint-test-job.service)"
systemctl start hcmaint-test-tight.service; expect "tightest sandbox: start returns success" 0 $?
check "tight job ran" test -s "$R/marks/tight"

echo "# L2. a job due during maintenance: waits, alerts, exits 73, is retried, runs when the lock is released"
bash "$MB/hyperchat-maint-lock" run --reason "hcmaint-test-holder" -- sleep 60 2>"$R/holder.err" & HOLDER=$!
wait_for 5 test -s "$HYPERCHAT_MAINT_RUNDIR/holder" || fail "holder never took the lock"
: >"$R/marks/job"; rm -f "$R/marks/onfailure"
systemctl start --no-block hcmaint-test-job.service
sleep 1.5; expect "job is waiting (activating/start)" "start" "$(substate hcmaint-test-job.service)"
sleep 3.5   # --wait 4 exhausted by now
wait_for 10 bash -c "[ \"\$(systemctl show -p SubState --value hcmaint-test-job.service)\" = failed ]" || fail "job did not fail after the wait"
expect "unit failed with the wrapper's status" 73 "$(status_of hcmaint-test-job.service)"
expect "job did NOT run while the lock was held" 0 "$(wc -l <"$R/marks/job")"
wait_for 5 test -s "$R/run/alert/hcmaint-test-job.service" || fail "no alert detail written from inside the sandbox"
check "alert detail says waiting or exhausted" grep -qE '^kind=(waiting|exhausted)' "$R/run/alert/hcmaint-test-job.service"
wait_for 10 bash -c "journalctl -u 'hcmaint-test-alert@hcmaint-test-job.service.service' --no-pager -o cat 2>/dev/null | grep -q 'maintenance interlock'" \
  && ok "alert unit rendered the message: $(journalctl -u 'hcmaint-test-alert@hcmaint-test-job.service.service' --no-pager -o cat | grep -m1 'message:' | cut -c1-120)" \
  || fail "alert unit did not render a message (journalctl -u hcmaint-test-alert@...)"
wait_for 5 test -s "$R/marks/onfailure" && ok "MEASURED: the unit's OnFailure= fired on the exit-73 failure, loudly: $(head -1 "$R/marks/onfailure") (systemd $(systemctl --version | head -1 | cut -d' ' -f2))" \
  || fail "MEASURED: OnFailure= did not fire on the exit-73 failure (systemd $(systemctl --version | head -1 | cut -d' ' -f2))"
# The first drop-in design (RestartForceExitStatus=73 + RestartSec + RestartMode=direct, no Restart=) was refused by the
# runner's systemd 255 ("Service has RestartForceExitStatus= set, which isn't allowed for Type=oneshot services"); the
# exact combination is re-verified here and the result printed, whatever it is: the design no longer depends on it.
V="$R/vrf"; mkdir -p "$V"; printf '[Service]\nType=oneshot\nExecStart=/bin/true\nRestartForceExitStatus=73\nRestartSec=30min\nRestartMode=direct\n' >"$V/hcmaint-vrf.service"
vout=$(SYSTEMD_UNIT_PATH="$V:" systemd-analyze verify "$V/hcmaint-vrf.service" 2>&1 || true)
if grep -q "isn't allowed for Type=oneshot" <<<"$vout"; then ok "MEASURED: systemd $(systemctl --version | head -1 | cut -d' ' -f2) refuses the old restart lines on Type=oneshot: $(grep -o 'Service has [^,]*' <<<"$vout" | head -1)"
else ok "MEASURED: systemd $(systemctl --version | head -1 | cut -d' ' -f2) accepts RestartForceExitStatus=73 + RestartMode=direct on Type=oneshot in this probe (the full drop-ins were refused on 255 in CI run 49206425932)"; fi
kill "$HOLDER" 2>/dev/null; wait "$HOLDER" 2>/dev/null; pkill -f "^sleep 60$" 2>/dev/null
systemctl reset-failed hcmaint-test-job.service; systemctl start hcmaint-test-job.service; expect "started again after the release (the next timer run): success" 0 $?
expect "...and the job ran" 1 "$(wc -l <"$R/marks/job")"

echo "# L2b. the backup script under its unit's sandbox: self-wrapped, waits for the lock, runs after the release"
bash "$MB/hyperchat-maint-lock" run --reason "hcmaint-test-holder" -- sleep 60 2>"$R/holder.err" & HOLDER=$!
wait_for 5 test -s "$HYPERCHAT_MAINT_RUNDIR/holder" || fail "holder never took the lock"
systemctl reset-failed hcmaint-test-pgb.service 2>/dev/null; systemctl start --no-block hcmaint-test-pgb.service
sleep 2; expect "backup unit is waiting behind the wrapper" start "$(substate hcmaint-test-pgb.service)"
check "the wrapper runs inside the backup unit as hyperchat-dev-pgbackup.service" bash -c "journalctl -u hcmaint-test-pgb.service --no-pager -o cat | grep -q 'hyperchat-dev-pgbackup.service: maintenance holds the lock'"
kill "$HOLDER" 2>/dev/null; wait "$HOLDER" 2>/dev/null; pkill -f "^sleep 60$" 2>/dev/null
wait_for 15 bash -c "[ \"\$(systemctl show -p SubState --value hcmaint-test-pgb.service)\" != start ]" || fail "backup unit did not proceed after the release"
wait_for 10 bash -c "journalctl -u hcmaint-test-pgb.service --no-pager -o cat | grep -q 'hyperchat-dev-pgbackup.service: starting job'" \
  && ok "the wrapper handed over to the backup script after the release (it then refuses here: no PostgreSQL tools)" \
  || fail "the backup script did not run after the release: $(journalctl -u hcmaint-test-pgb.service --no-pager -o cat | tail -3 | tr '\n' ' ')"
systemctl reset-failed hcmaint-test-pgb.service 2>/dev/null

echo "# L2c. a waiting job stopped (as a reboot stops it) is reported by boot-check from the journal, and the alert unit renders it"
bash "$MB/hyperchat-maint-lock" run --reason "hcmaint-test-holder" -- sleep 60 2>"$R/holder.err" & HOLDER=$!
wait_for 5 test -s "$HYPERCHAT_MAINT_RUNDIR/holder" || fail "holder never took the lock"
systemctl reset-failed hcmaint-test-tight.service 2>/dev/null; since_ts=$(date '+%Y-%m-%d %H:%M:%S'); systemctl start --no-block hcmaint-test-tight.service
# stop it only once its wrapper is waiting (a busy runner may take seconds to get there)
wait_for 20 bash -c "journalctl -u hcmaint-test-tight.service --since '$since_ts' --no-pager -o cat | grep -q 'maintenance holds the lock'" || fail "the unit never reached the wait"
systemctl stop hcmaint-test-tight.service
expect "stopped while waiting: the wrapper's status" 143 "$(status_of hcmaint-test-tight.service)"
kill "$HOLDER" 2>/dev/null; wait "$HOLDER" 2>/dev/null; pkill -f "^sleep 60$" 2>/dev/null
rm -f "$R/run/alert/hcmaint-test-tight.service"
check "the off-site unit's sandbox itself started the alert unit" bash -c "journalctl -u 'hcmaint-test-alert@hcmaint-test-tight.service.service' --no-pager -o cat | grep -q 'stopped while waiting'"
rm -f "$R"/state/notrun/*   # the journal alone must be enough here
systemd-run -q --wait --unit=hcmaint-test-forger echo 'hyperchat-maint-jobwrap: ALERT (stopped): hcmaint-test-job.service NOT run: forged'
export HYPERCHAT_MAINT_BOOT_TRIES=1 HYPERCHAT_MAINT_WRAPPED_UNITS="hcmaint-test-tight hcmaint-test-job"
HYPERCHAT_MAINT_BOOT=0 HYPERCHAT_MAINT_STATEDIR="$R/state" bash "$MB/hyperchat-maint-drain" boot-check 2>"$R/boot.err"; expect "boot-check (this boot's journal) fails while the webhook is not configured" 1 $?
check "a line forged by another unit is not reported" not_in 'hcmaint-test-job.service' "$R/boot.err"
check "the undelivered record is kept" test -e "$R/state/notrun/hcmaint-test-tight.service"
check "boot-check found the stopped job in the journal" grep -q 'hcmaint-test-tight.service' "$R/boot.err"
check "...and wrote a notrun alert for it" grep -q '^kind=notrun' "$R/run/alert/hcmaint-test-tight.service"
wait_for 10 bash -c "journalctl -u 'hcmaint-test-alert@hcmaint-test-tight.service.service' --no-pager -o cat | grep -q 'NOT RUN before the reboot'" && ok "alert unit rendered the not-run message" || fail "alert unit did not render the not-run message"
mkdir -p /run/systemd/system/hcmaint-test-alert@.service.d; printf '[Service]\nExecStart=\nExecStart=/bin/true\n' >/run/systemd/system/hcmaint-test-alert@.service.d/sent.conf; systemctl daemon-reload
HYPERCHAT_MAINT_BOOT=0 HYPERCHAT_MAINT_STATEDIR="$R/state" bash "$MB/hyperchat-maint-drain" boot-check 2>"$R/boot.err"; expect "boot-check once the alert unit succeeds" 0 $?
check "...the record is gone" test ! -e "$R/state/notrun/hcmaint-test-tight.service"
rm -rf /run/systemd/system/hcmaint-test-alert@.service.d; systemctl daemon-reload
systemctl reset-failed hcmaint-test-tight.service 2>/dev/null

echo "# L2e. PostgreSQL stopped under the lock takes a waiting backup with it (Requires=): reported, and not with an older alert's text"
PGBA="hcmaint-test-alert@stopped:hyperchat-dev-pgbackup.service.service"
printf '[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/bin/true\n' >/run/systemd/system/hcmaint-test-pg.service
mkdir -p /run/systemd/system/hcmaint-test-pgb.service.d
printf '[Unit]\nAfter=hcmaint-test-pg.service\nRequires=hcmaint-test-pg.service\n' >/run/systemd/system/hcmaint-test-pgb.service.d/cluster.conf
systemctl daemon-reload; systemctl start hcmaint-test-pg.service
printf 'kind=notrun\ninstance=x\nhost=h\nat=old\ntext=OLD-TEXT\n' >"$R/run/alert/hyperchat-dev-pgbackup.service"
bash "$MB/hyperchat-maint-lock" run --reason "hcmaint-test-holder" -- sleep 60 2>"$R/holder.err" & HOLDER=$!
wait_for 5 test -s "$HYPERCHAT_MAINT_RUNDIR/holder" || fail "holder never took the lock"
waits() { journalctl -u hcmaint-test-pgb.service --since "@$L2E" --no-pager -o cat | grep -c 'maintenance holds the lock'; }
L2E=$(date +%s); sleep 1; systemctl start --no-block hcmaint-test-pgb.service
at_least() { [ "$(waits)" -ge "$1" ]; }
wait_for 20 at_least 1 || fail "the backup never reached the wait"
systemctl stop hcmaint-test-pg.service
expect "stop: systemd ended the waiting backup" 143 "$(status_of hcmaint-test-pgb.service)"
wait_for 10 bash -c "journalctl -u '$PGBA' --since '@$L2E' --no-pager -o cat | grep -q 'stopped while waiting: hyperchat-dev-pgbackup.service'" && ok "the alert names the unit and what happened" || fail "no usable alert for the stopped backup"
check "no alert repeated the older text" bash -c "! journalctl -u 'hcmaint-test-alert@*' --since '@$L2E' --no-pager -o cat | grep -q OLD-TEXT"
systemctl start hcmaint-test-pg.service; systemctl start --no-block hcmaint-test-pgb.service; wait_for 20 at_least 2 || fail "the backup never waited again"
systemctl restart hcmaint-test-pg.service
wait_for 20 at_least 3 && ok "restart: systemd started the backup again and it waits again" || fail "the backup was not restarted with PostgreSQL"
echo "# L2f. the holder allows the backup that is already waiting; and an off-site start queued behind it (After=)"
kill "$HOLDER" 2>/dev/null; wait "$HOLDER" 2>/dev/null; pkill -f "^sleep 60$" 2>/dev/null; systemctl stop hcmaint-test-pgb.service 2>/dev/null
printf '[Unit]\nAfter=hcmaint-test-tight.service\n' >/run/systemd/system/hcmaint-test-job.service.d-after; mkdir -p /run/systemd/system/hcmaint-test-job.service.d
mv /run/systemd/system/hcmaint-test-job.service.d-after /run/systemd/system/hcmaint-test-job.service.d/after.conf
mkdir -p /run/systemd/system/hcmaint-test-tight.service.d
printf "[Service]\nExecStart=\nExecStart=/usr/bin/bash $MB/hyperchat-maint-jobwrap --unit %%n --wait forever -- /usr/bin/bash -c 'date +%%%%s >>$R/marks/tight'\n" >/run/systemd/system/hcmaint-test-tight.service.d/forever.conf
systemctl daemon-reload
cat >"$R/kit.sh" <<KIT
L="bash $MB/hyperchat-maint-lock"
waiting() { for _ in \$(seq 200); do journalctl -u hcmaint-test-tight.service --since "@\$1" --no-pager -o cat | grep -q 'maintenance holds the lock' && return 0; sleep 0.1; done; return 1; }
systemctl reset-failed hcmaint-test-tight.service hcmaint-test-job.service 2>/dev/null
t=\$(date +%s); sleep 1; systemctl start --no-block hcmaint-test-tight.service; waiting \$t || exit 21
timeout 30 \$L allow hcmaint-test-tight.service -- systemctl start hcmaint-test-tight.service || exit 22
t=\$(date +%s); sleep 1; systemctl start --no-block hcmaint-test-tight.service; waiting \$t || exit 23
printf 'pid=2147483000\\nstart=1\\n' >$R/run/allow/hcmaint-test-tight.service   # a stale marker must not stop the predecessor fix
# what a second maintenance (its own lock and state) records of the waiting unit and of the one queued behind it
systemctl start --no-block hcmaint-test-job.service; sleep 0.5
HYPERCHAT_MAINT_LOCK=$R/lock/second HYPERCHAT_MAINT_JOBS_LOCK=$R/lock/second-jobs HYPERCHAT_MAINT_RUNDIR=$R/run2 HYPERCHAT_MAINT_STATEDIR=$R/state2 \\
  HYPERCHAT_MAINT_FOREVER_TIMERS="hcmaint-test-tight hcmaint-test-job hcmaint-test-pg" \$L run -- cp $R/state2/holder.state $R/second.state
timeout 30 \$L allow hcmaint-test-job.service -- systemctl start hcmaint-test-job.service || exit 24
KIT
: >"$R/marks/tight"; : >"$R/marks/job"
bash "$MB/hyperchat-maint-lock" run --reason kit -- bash "$R/kit.sh" 2>"$R/kit.err"; expect "a kit that joins a waiting run, then starts a unit ordered after one (21-24 = the step that failed)" 0 $?
expect "both waiting runs happened" 2 "$(wc -l <"$R/marks/tight")"; expect "the unit ordered after it ran" 1 "$(wc -l <"$R/marks/job")"
expect "a second maintenance records the waiting and the queued unit, and not the third" "waiting=hcmaint-test-tight.service waiting=hcmaint-test-job.service" "$(grep -E '^(waiting|unread)=' "$R/second.state" | tr '\n' ' ' | sed 's/ $//')"
check "the predecessor was let in because of the queued start" grep -q 'queued behind hcmaint-test-tight.service' "$R/kit.err"
rm -rf /run/systemd/system/hcmaint-test-{pgb,job,tight}.service.d; systemctl daemon-reload

echo "# L2d. no log at all: boot-check finds a run skipped by the reboot from the holder record and the REAL timer stamp"
cat >/run/systemd/system/hcmaint-test-pers.service <<UNIT
[Unit]
Description=interlock live test: the job of a persistent timer
[Service]
Type=oneshot
ExecStart=/bin/true
UNIT
cat >/run/systemd/system/hcmaint-test-pers.timer <<UNIT
[Unit]
Description=interlock live test: a persistent timer
[Timer]
OnCalendar=*:*:0/2
AccuracySec=1s
Persistent=true
UNIT
# the record comes from a real run that an orderly shutdown ends: a systemctl that answers "stopping" to that one question
printf '#!/bin/sh\n[ "$1" = is-system-running ] && [ -e "%s" ] && { echo stopping; exit 1; }\nexec systemctl "$@"\n' "$R/stopping" >"$MB/sc"
printf '#!/bin/bash\nexec /bin/sh %s "$@"\n' "$MB/sc" >/usr/local/sbin/hcmaint-test-systemctl; chmod 755 /usr/local/sbin/hcmaint-test-systemctl
HYPERCHAT_MAINT_SYSTEMCTL=/usr/local/sbin/hcmaint-test-systemctl HYPERCHAT_MAINT_BOOT_ID=the-boot-before HYPERCHAT_MAINT_STATEDIR="$R/state" \
  bash "$MB/hyperchat-maint-lock" run --reason "live test" -- sleep 60 2>"$R/holder.err" & HOLDER=$!
wait_for 5 test -s "$R/state/holder.state" || fail "no persistent holder record"
systemctl daemon-reload; systemctl start hcmaint-test-pers.timer
# a calendar (realtime) timer, as the forever jobs' are: its trigger is what Persistent= stamps (a monotonic one may not be)
wait_for 20 bash -c "systemctl show -p LastTriggerUSec --value --timestamp=unix hcmaint-test-pers.timer | grep -qE '^(@[0-9]|[A-Z][a-z]{2} [0-9]{4}-)'" \
  || fail "the test timer never triggered (LastTriggerUSec=$(systemctl show -p LastTriggerUSec --value --timestamp=unix hcmaint-test-pers.timer))"
now=$(date +%s)
touch "$R/stopping"; kill -TERM "$HOLDER"; wait "$HOLDER" 2>/dev/null; rm -f "$R/stopping" /usr/local/sbin/hcmaint-test-systemctl
check "the shutdown left the holder record in place" grep -q '^boot_id=the-boot-before$' "$R/state/holder.state"
rm -f "$R/run/alert/hcmaint-test-pers.service"
HYPERCHAT_MAINT_FOREVER_TIMERS=hcmaint-test-pers HYPERCHAT_MAINT_BOOT_START=$((now + 5)) HYPERCHAT_MAINT_BOOT=0 HYPERCHAT_MAINT_STATEDIR="$R/state" \
  bash "$MB/hyperchat-maint-drain" boot-check 2>"$R/boot.err"; expect "boot-check with a previous-boot holder record (webhook not configured)" 1 $?
check "the skipped run is reported from systemd's own timer stamp (no log)" grep -q 'no log needed' "$R/run/alert/hcmaint-test-pers.service"
check "the holder record is consumed" test ! -e "$R/state/holder.state"
systemctl stop hcmaint-test-pers.timer 2>/dev/null

echo "# L3. deadlock avoidance through systemctl start from inside the holder"
: >"$R/marks/job"
t0=$(date +%s)
bash "$MB/hyperchat-maint-lock" run -- bash -c "bash '$MB/hyperchat-maint-lock' allow hcmaint-test-job.service hcmaint-test-tight.service -- bash -c 'systemctl start hcmaint-test-job.service && systemctl start hcmaint-test-tight.service'" 2>"$R/l3.err"
expect "holder's own units completed inside its lock (scoped allow)" 0 $?
check "...in under the 4 s wait (took $(( $(date +%s) - t0 )) s)" test $(( $(date +%s) - t0 )) -lt 4
expect "job ran" 1 "$(wc -l <"$R/marks/job")"
check "the wrapper saw the allow marker from inside the sandbox" bash -c "journalctl -u hcmaint-test-tight.service --no-pager -o cat | grep -q 'inside the maintenance lock'"
: >"$R/marks/job"
# Outside an allow window the holder's own unit waits for the lock the holder holds: the start blocks for the unit's
# whole wait, then fails with 73 and nothing has run. That is the deadlock `allow` exists for (bounded by --wait).
bash "$MB/hyperchat-maint-lock" run -- bash -c "systemctl start hcmaint-test-job.service; rc=\$?; wc -l <$R/marks/job >$R/marks/l3count; exit \$rc" 2>/dev/null; rc=$?
check "a unit NOT allowed fails inside the holder after its wait (start exited $rc)" test "$rc" -ne 0
expect "...with the wrapper's status" 73 "$(status_of hcmaint-test-job.service)"
expect "...and had not run while the lock was still held" 0 "$(cat "$R/marks/l3count")"
systemctl stop hcmaint-test-job.service 2>/dev/null; systemctl reset-failed hcmaint-test-job.service 2>/dev/null
wait_for 10 bash -c "[ \"\$(systemctl show -p SubState --value hcmaint-test-job.service)\" = dead ]" || fail "job did not settle after stop"
: >"$R/marks/job"
# the allow window is scoped: after the holder's own start returns, a second (timer-fired) start of the same unit waits
bash "$MB/hyperchat-maint-lock" run -- bash -c "bash '$MB/hyperchat-maint-lock' allow hcmaint-test-job.service -- systemctl start hcmaint-test-job.service; systemctl start hcmaint-test-job.service; rc=\$?; wc -l <$R/marks/job >$R/marks/l3count; exit \$rc" 2>/dev/null; rc=$?
check "second start of the same unit OUTSIDE its allow window waits and fails (exited $rc)" test "$rc" -ne 0
expect "...only the allowed start ran while the lock was held" 1 "$(cat "$R/marks/l3count")"
systemctl stop hcmaint-test-job.service 2>/dev/null; systemctl reset-failed hcmaint-test-job.service 2>/dev/null
wait_for 10 bash -c "[ \"\$(systemctl show -p SubState --value hcmaint-test-job.service)\" = dead ]" || fail "job did not settle after stop"

echo "# L4. a service user in the group takes the jobs lock; the root lock is closed to it"
systemctl start hcmaint-test-user.service; expect "service-user job runs on the jobs lock" 0 $?
check "...as a non-root uid" test "$(cat "$R/marks/user" 2>/dev/null)" != 0 -a -n "$(cat "$R/marks/user" 2>/dev/null)"
systemctl start hcmaint-test-userroot.service 2>/dev/null; rc=$?
check "service user cannot use the root lock (start exited $rc)" test "$rc" -ne 0
expect "...exit status 73 (refused, retried, never silently skipped)" 73 "$(status_of hcmaint-test-userroot.service)"
check "...and the job did not run" test ! -e "$R/marks/userroot"

echo "# L7. pause-and-drain worker step under a real systemd: SIGTERM only, no stop job, Restart=always handled"
export HYPERCHAT_MAINT_STATEDIR="$R/state"
systemctl start hyperchat-hcmaint-test-worker-stubborn.service hyperchat-hcmaint-test-worker-nice.service
spid=$(systemctl show -p MainPID --value hyperchat-hcmaint-test-worker-stubborn.service)
bash "$MB/hyperchat-maint-drain" pause --name live --timers hcmaint-test-none --timeout 2 --stop-worker hyperchat-hcmaint-test-worker-stubborn --accept-shutdown-grace-cancel --db-idle-cmd "echo 0" --worker-timeout 3 2>"$R/drain.err"; rc=$?
expect "a worker that ignores SIGTERM: pause refused" 70 "$rc"
expect "...its main process is still alive (no SIGKILL, no stop job)" "$spid" "$(systemctl show -p MainPID --value hyperchat-hcmaint-test-worker-stubborn.service)"
expect "...unit still active" active "$(systemctl is-active hyperchat-hcmaint-test-worker-stubborn.service)"
check "...record kept (worker-stopping) and alert sent" bash -c "grep -q '^phase=worker-stopping' '$R/state/drain-live.state' && grep -q '^kind=paused' '$R/run/alert/drain-live'"
bash "$MB/hyperchat-maint-drain" resume --name live 2>/dev/null; expect "resume clears the record, worker untouched" 0 $?
npid=$(systemctl show -p MainPID --value hyperchat-hcmaint-test-worker-nice.service)
bash "$MB/hyperchat-maint-drain" pause --name live --timers hcmaint-test-none --timeout 2 --stop-worker hyperchat-hcmaint-test-worker-nice --accept-shutdown-grace-cancel --db-idle-cmd "echo 0" --worker-timeout 10 2>"$R/drain.err"; rc=$?
expect "a worker that honours SIGTERM: paused" 0 "$rc"
expect "...unit inactive, not restarted (Restart=always cancelled by the stop)" inactive "$(systemctl is-active hyperchat-hcmaint-test-worker-nice.service)"
check "...it was recorded active" grep -q '^worker hyperchat-hcmaint-test-worker-nice.service [a-z-]* active$' "$R/state/drain-live.state"
bash "$MB/hyperchat-maint-drain" resume --name live 2>/dev/null; expect "resume starts it again" 0 $?
expect "...unit active again" active "$(systemctl is-active hyperchat-hcmaint-test-worker-nice.service)"
check "...with a new main pid (pid $npid is gone)" test "$(systemctl show -p MainPID --value hyperchat-hcmaint-test-worker-nice.service)" != "$npid"
systemctl stop hyperchat-hcmaint-test-worker-stubborn.service hyperchat-hcmaint-test-worker-nice.service 2>/dev/null

echo "# L8. the install check on an installed host: RESULT PASS without /etc/group membership; FAIL without the group in the unit"
real_paths() { env -u HYPERCHAT_MAINT_LOCK -u HYPERCHAT_MAINT_JOBS_LOCK -u HYPERCHAT_MAINT_RUNDIR -u HYPERCHAT_MAINT_STATEDIR -u HYPERCHAT_MAINT_GROUP -u HYPERCHAT_MAINT_LIB "$@"; }
IC=1; groupadd --system hyperchat-maint; useradd --system --no-create-home --shell /usr/sbin/nologin hcmaint-test-ic
install -m 0755 "$MAINT/hyperchat-maint-install-check" /usr/local/sbin/; install -m 0750 "$REPO/deploy/backup/hyperchat-pgbackup.sh" /usr/local/sbin/hyperchat-pgbackup
install -m 0644 "$MAINT/tmpfiles.d/hyperchat-maint.conf" /etc/tmpfiles.d/; systemd-tmpfiles --create /etc/tmpfiles.d/hyperchat-maint.conf
install -m 0644 "$MAINT/hyperchat-maint-alert@.service" "$MAINT/hyperchat-maint-boot-check.service" /etc/systemd/system/
printf '[Service]\nType=oneshot\nUser=hcmaint-test-ic\nExecStart=/usr/bin/id -Gn\n' >/etc/systemd/system/hcmaint-test-ic.service; mkdir -p /etc/systemd/system/hcmaint-test-ic.service.d
sed 's|^\(ExecStart=/usr/local/sbin/hyperchat-maint-jobwrap .* -- \).*|\1/usr/bin/id -Gn|' "$MAINT/dropins/hyperchat-rates.service.d/50-hyperchat-maint.conf" >/etc/systemd/system/hcmaint-test-ic.service.d/50-hyperchat-maint.conf
systemctl daemon-reload; systemctl enable -q hyperchat-maint-boot-check.service
real_paths hyperchat-maint-install-check >"$R/ic.out" 2>&1; rc=$?; expect "install check" 0 "$rc"; [ "$rc" = 0 ] || grep FAIL "$R/ic.out"
check "...RESULT PASS, the user not being a member" bash -c "grep -qx 'RESULT PASS' '$R/ic.out' && ! id -nG hcmaint-test-ic | grep -q hyperchat-maint"
systemctl start hcmaint-test-ic.service; check "the unit really has the group" bash -c "journalctl -u hcmaint-test-ic.service --no-pager -o cat | grep -qw hyperchat-maint"
sed -i '/^SupplementaryGroups=/d' /etc/systemd/system/hcmaint-test-ic.service.d/50-hyperchat-maint.conf; systemctl daemon-reload
real_paths hyperchat-maint-install-check >"$R/ic.out" 2>&1; expect "without SupplementaryGroups=" 1 $?
check "...for that reason" grep -q 'FAIL hcmaint-test-ic.service: .*without SupplementaryGroups=hyperchat-maint' "$R/ic.out"
drop_install_check

echo "# L6. systemd-analyze verify accepts the drop-ins over the repository's units and the shipped units"
V="$R/verify"; mkdir -p "$V"
for f in "$REPO"/deploy/backup/*.service "$REPO"/deploy/backup/*.timer "$REPO"/deploy/systemd/*.service "$REPO"/deploy/systemd/*.timer \
         "$REPO"/deploy/systemd/*.socket "$REPO"/deploy/systemd/*.slice "$REPO"/deploy/pgpolicy/*.service "$REPO"/deploy/pgpolicy/*.timer \
         "$MAINT/hyperchat-maint-alert@.service" "$MAINT/hyperchat-maint-boot-check.service"; do [ -e "$f" ] && install -m 0644 "$f" "$V/"; done
for u in hyperchat-maint-alert@.service hyperchat-maint-boot-check.service; do
  if SYSTEMD_UNIT_PATH="$V:" systemd-analyze verify --recursive-errors=no "$V/$u" >"$R/verify.err" 2>&1; then ok "verify $u"; else fail "verify $u: $(head -2 "$R/verify.err" | tr '\n' ' ')"; fi
done
mkdir -p "$V/hyperchat-dev-pgbackup.service.d"; install -m 0644 "$REPO"/deploy/backup/hyperchat-dev-pgbackup.service.d/*.conf "$V/hyperchat-dev-pgbackup.service.d/"
for d in "$MAINT"/dropins/*.service.d; do
  u=$(basename "$d" .d)
  if [ -e "$V/$u" ]; then upath="$V:"; target="$V/$u"
  elif [ -e "/lib/systemd/system/$u" ]; then upath="$V:/lib/systemd/system:"; target="$u"
  else echo "  skip verify $u (base unit not on this host)"; continue; fi
  mkdir -p "$V/$u.d"; install -m 0644 "$d"/*.conf "$V/$u.d/"
  if SYSTEMD_UNIT_PATH="$upath" systemd-analyze verify --recursive-errors=no "$target" >"$R/verify.err" 2>&1 && ! grep -qi 'hyperchat-maint' "$R/verify.err"; then ok "verify $u"
  else fail "verify $u: $(head -2 "$R/verify.err" | tr '\n' ' ')"; fi
done

echo "live_systemd.sh: $PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
