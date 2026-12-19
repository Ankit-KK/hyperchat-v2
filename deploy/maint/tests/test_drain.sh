#!/usr/bin/env bash
# Pause-and-drain state handling against a fake systemctl: exact state restore (active, inactive, disabled, absent),
# a running pass that finishes on its own, the bounded wait that refuses and restores, the worker as an explicit step,
# "already paused", a reboot between pause and resume, the failed-operation path (left paused, alert), and the proof
# that no financial service is ever stopped. Run: bash deploy/maint/tests/test_drain.sh
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
export FAKE_SYSTEMD_DIR="$T/units"; mkdir -p "$FAKE_SYSTEMD_DIR"
cp "$HERE/fake-systemctl" "$HYPERCHAT_MAINT_SYSTEMCTL"; chmod +x "$HYPERCHAT_MAINT_SYSTEMCTL"
D=$FAKE_SYSTEMD_DIR
unit() { echo "$3" >"$D/$1.enabled"; echo "$2" >"$D/$1.active"; }   # unit NAME ACTIVE ENABLED
reset_units() {
  rm -f "$D"/* "$HYPERCHAT_MAINT_RUNDIR"/alert/*; find "$HYPERCHAT_MAINT_STATEDIR" -type f -delete
  unit hyperchat-ledger-poster.timer active enabled;   unit hyperchat-ledger-poster.service inactive static
  unit hyperchat-paymonitor.timer active enabled;      unit hyperchat-paymonitor.service inactive static
  unit hyperchat-paymonitor-stripe.timer inactive disabled; unit hyperchat-paymonitor-stripe.service inactive static
  unit hyperchat-invscan.timer active enabled;         unit hyperchat-invscan.service inactive static
  # hyperchat-settlement-sync: not installed on this host
  unit hyperchat-worker.service active enabled; touch "$D/hyperchat-worker.service.startable"
  : >"$D/calls.log"
}
no_service_stopped() { ! grep -q 'stop .*\.service' "$D/calls.log"; }
worker_stopped_after_timers() { awk '/stop .*timer/{t=NR} /stop.*hyperchat-worker.service/{w=NR} END{exit !(w>t)}' "$D/calls.log"; }
STATE="$HYPERCHAT_MAINT_STATEDIR/drain-t.state"

echo "# 1. pause records and stops the timers, resume restores exactly"
reset_units
"$DRAIN" pause --name t --env dev --timeout 2 2>"$T/err"; expect_rc "pause" 0 $?
check "state file written" test -s "$STATE"
check "active enabled timer recorded" grep -q '^timer hyperchat-ledger-poster.timer enabled active$' "$STATE"
check "inactive disabled timer recorded" grep -q '^timer hyperchat-paymonitor-stripe.timer disabled inactive$' "$STATE"
check "absent unit recorded as absent" grep -q '^timer hyperchat-settlement-sync.timer absent absent$' "$STATE"
check "boot id recorded" grep -q "^boot_id=$(cat /proc/sys/kernel/random/boot_id)$" "$STATE"
check "every installed timer stopped" test "$(grep -c 'stop .*\.timer' "$D/calls.log")" = 4
check "no service was stopped" no_service_stopped
check "worker untouched without --stop-worker" test "$(cat "$D/hyperchat-worker.service.active")" = active
"$DRAIN" status --name t >"$T/out"; expect_rc "status reports paused (exit 1)" 1 $?
check "status lists recorded and current state" grep -q 'hyperchat-ledger-poster.timer.*recorded enabled=enabled active=active.*now enabled=enabled active=inactive' "$T/out"
"$DRAIN" pause --name t --env dev 2>/dev/null; expect_rc "pause again is refused" 71 $?
: >"$D/calls.log"
"$DRAIN" resume --name t 2>"$T/err"; expect_rc "resume" 0 $?
check "state file removed" test ! -e "$STATE"
check "active timers started again" test "$(grep -c 'start .*\.timer' "$D/calls.log")" = 3
check "the disabled, inactive timer stays inactive" test "$(cat "$D/hyperchat-paymonitor-stripe.timer.active")" = inactive
check "nothing enabled or disabled" not grep -q "other" "$D/calls.log"
"$DRAIN" status --name t >/dev/null; expect_rc "status not paused (exit 0)" 0 $?
"$DRAIN" resume --name t 2>/dev/null; expect_rc "resume with nothing paused is refused" 71 $?

echo "# 2. a running financial pass finishes on its own; pause waits for it"
reset_units; echo active >"$D/hyperchat-ledger-poster.service.active"
( sleep 1.2; echo inactive >"$D/hyperchat-ledger-poster.service.active" ) &
t0=$(date +%s); "$DRAIN" pause --name t --env dev --timeout 10 2>/dev/null; expect_rc "pause waited for the pass" 0 $?
check "it took at least a second" test $(( $(date +%s) - t0 )) -ge 1
check "the running service was never stopped" no_service_stopped
wait; "$DRAIN" resume --name t 2>/dev/null

echo "# 3. a pass that does not finish within the bound: refused, timers back exactly, no state file"
reset_units; echo active >"$D/hyperchat-paymonitor.service.active"
"$DRAIN" pause --name t --env dev --timeout 1 2>"$T/err"; expect_rc "pause refused" 70 $?
check "refusal names the running service" grep -q 'hyperchat-paymonitor.service(active)' "$T/err"
check "running service still untouched" no_service_stopped
for u in hyperchat-ledger-poster hyperchat-paymonitor hyperchat-invscan; do check "$u.timer active again" test "$(cat "$D/$u.timer.active")" = active; done
check "disabled timer still inactive" test "$(cat "$D/hyperchat-paymonitor-stripe.timer.active")" = inactive
check "no state file after a refusal" test ! -e "$STATE"

echo "# 4. the worker is an explicit, gated step after the drain, and comes back on resume"
reset_units; echo 0 >"$T/tx"
"$DRAIN" pause --name t --env dev --timeout 2 --stop-worker 2>"$T/err"; expect_rc "--stop-worker without accepting the 50 s cancel is refused" 71 $?
check "...citing the runner" grep -q 'runner.py:172-174' "$T/err"
check "...nothing stopped" test "$(cat "$D/hyperchat-ledger-poster.timer.active")" = active
"$DRAIN" pause --name t --env dev --timeout 2 --stop-worker --accept-shutdown-grace-cancel 2>"$T/err"; expect_rc "--stop-worker without the database gate is refused" 64 $?
W=(--stop-worker --accept-shutdown-grace-cancel --db-idle-cmd "cat $T/tx" --worker-timeout 2)
"$DRAIN" pause --name t --env dev --timeout 2 "${W[@]}" 2>/dev/null; expect_rc "pause with --stop-worker" 0 $?
check "worker signalled with systemctl kill (SIGTERM to main), then stop after its main pid exited" bash -c "grep -q '^kill hyperchat-worker.service$' '$D/calls.log' && grep -q '^stop hyperchat-worker.service$' '$D/calls.log'"
check "worker stopped" test "$(cat "$D/hyperchat-worker.service.active")" = inactive
check "worker stop came after every timer stop" worker_stopped_after_timers
check "worker recorded" grep -q '^worker hyperchat-worker.service enabled active$' "$STATE"
"$DRAIN" resume --name t 2>/dev/null; expect_rc "resume" 0 $?
check "worker started again" test "$(cat "$D/hyperchat-worker.service.active")" = active

echo "# 4b. the database-idle gate: an open transaction of the worker's role refuses the stop and leaves everything as it was"
reset_units; echo 1 >"$T/tx"
"$DRAIN" pause --name t --env dev --timeout 2 "${W[@]}" 2>"$T/err"; expect_rc "refused while a transaction is open" 70 $?
check "worker untouched" test "$(cat "$D/hyperchat-worker.service.active")" = active
check "no stop was sent to the worker" not grep -q 'hyperchat-worker' "$D/calls.log"
check "timers restored" test "$(cat "$D/hyperchat-ledger-poster.timer.active")" = active
check "no state file" test ! -e "$STATE"
echo "# 4c. a worker whose main process ignores SIGTERM: left alive, no stop job (no SIGKILL), timers back, record kept, alert"
reset_units; echo 0 >"$T/tx"; touch "$D/hyperchat-worker.service.ignoreterm"
"$DRAIN" pause --name t --env dev --timeout 2 "${W[@]}" 2>"$T/err"; expect_rc "refused when the worker does not stop" 70 $?
check "exactly one SIGTERM, no stop job" bash -c "[ \"\$(grep -c 'hyperchat-worker' '$D/calls.log')\" = 1 ] && grep -q '^kill hyperchat-worker.service$' '$D/calls.log'"
check "worker still active, untouched otherwise" test "$(cat "$D/hyperchat-worker.service.active")" = active
check "timers restored" test "$(cat "$D/hyperchat-ledger-poster.timer.active")" = active
check "record kept with phase worker-stopping" grep -q '^phase=worker-stopping' "$STATE"
check "alert written" grep -q '^kind=paused' "$HYPERCHAT_MAINT_RUNDIR/alert/drain-t"
rm -f "$D/hyperchat-worker.service.ignoreterm"
"$DRAIN" resume --name t 2>/dev/null; expect_rc "resume later leaves the running worker running and clears the record" 0 $?
check "worker active after resume" test "$(cat "$D/hyperchat-worker.service.active")" = active
check "record cleared" test ! -e "$STATE"

echo "# 5. a reboot between pause and resume: recognised, reconciled, no stale state left"
reset_units
"$DRAIN" pause --name t --env dev --timeout 2 2>/dev/null
sed -i 's/^boot_id=.*/boot_id=00000000-0000-0000-0000-000000000000/' "$STATE"
for u in hyperchat-ledger-poster hyperchat-paymonitor hyperchat-invscan; do echo active >"$D/$u.timer.active"; done   # what boot does
"$DRAIN" resume --name t 2>"$T/err"; expect_rc "resume after reboot" 0 $?
check "reboot reported" grep -q 'rebooted since the pause' "$T/err"
check "state file removed after reboot resume" test ! -e "$STATE"
"$DRAIN" pause --name t --env dev --timeout 2 2>/dev/null
sed -i 's/^boot_id=.*/boot_id=00000000-0000-0000-0000-000000000000/' "$STATE"
"$DRAIN" pause --name t --env dev --timeout 2 2>"$T/err"; expect_rc "pause over a pre-reboot state file proceeds" 0 $?
check "...and said why" grep -q 'before the last reboot' "$T/err"
"$DRAIN" resume --name t 2>/dev/null

echo "# 6. a failed operation leaves the jobs paused and alerts"
reset_units
"$DRAIN" pause --name t --env dev --timeout 2 2>/dev/null
false || "$DRAIN" alert --name t --kind paused --text "deploy step 7 failed: financial timers stay paused until an operator resumes" 2>/dev/null
expect_rc "alert handed over" 0 $?
check "detail file for the alert unit" grep -q '^kind=paused' "$HYPERCHAT_MAINT_RUNDIR/alert/drain-t"
check "timers still stopped" test "$(cat "$D/hyperchat-ledger-poster.timer.active")" = inactive
"$DRAIN" status --name t >/dev/null; expect_rc "status still paused" 1 $?
"$DRAIN" alert --name t --kind bogus --text x 2>/dev/null; expect_rc "unknown alert kind refused" 64 $?
"$DRAIN" resume --name t 2>/dev/null

echo "# 7. a unit that cannot be restored keeps the state file"
reset_units
echo 0 >"$T/tx"; "$DRAIN" pause --name t --env dev --timeout 2 "${W[@]}" 2>/dev/null
rm -f "$D/hyperchat-worker.service.startable"
"$DRAIN" resume --name t 2>"$T/err"; expect_rc "resume fails" 1 $?
check "state file kept" test -e "$STATE"
check "the failure is named" grep -q 'could not start hyperchat-worker.service' "$T/err"

echo "# 9. an interrupted pause (SIGTERM during the wait) restores the timers and leaves no record"
reset_units; echo active >"$D/hyperchat-paymonitor.service.active"
"$DRAIN" pause --name t --env dev --timeout 30 2>"$T/err" & pp=$!
sleep 1; check "record written first (phase pausing)" grep -q '^phase=pausing' "$STATE"
check "timers stopped meanwhile" test "$(cat "$D/hyperchat-ledger-poster.timer.active")" = inactive
kill -TERM "$pp"; wait "$pp" 2>/dev/null; rc=$?
check "pause exited non-zero after SIGTERM (got $rc)" test "$rc" -ne 0
check "timers restored" test "$(cat "$D/hyperchat-ledger-poster.timer.active")" = active
check "no state file left" test ! -e "$STATE"
check "the running service was never stopped" no_service_stopped
echo "# 10. a pause killed outright (SIGKILL) leaves a complete record that resume restores"
reset_units; echo active >"$D/hyperchat-paymonitor.service.active"
"$DRAIN" pause --name t --env dev --timeout 30 2>/dev/null & pp=$!
sleep 1; kill -KILL "$pp"; wait "$pp" 2>/dev/null
check "record survives (phase pausing)" grep -q '^phase=pausing' "$STATE"
"$DRAIN" status --name t >"$T/out"; expect_rc "status shows it paused" 1 $?
check "status names the phase" grep -q 'phase pausing' "$T/out"
"$DRAIN" resume --name t 2>"$T/err"; expect_rc "resume restores a never-completed pause" 0 $?
check "...and said so" grep -q 'never completed' "$T/err"
check "timers back" test "$(cat "$D/hyperchat-ledger-poster.timer.active")" = active
echo "# 9b. an interrupted pause whose restore fails keeps the record and alerts"
reset_units; echo active >"$D/hyperchat-paymonitor.service.active"
"$DRAIN" pause --name t --env dev --timeout 30 2>"$T/err" & pp=$!
sleep 1; mv "$D/hyperchat-ledger-poster.timer.active" "$D/ledger.hold"; kill -TERM "$pp"; wait "$pp" 2>/dev/null
check "record kept as restore-failed" grep -q '^phase=restore-failed' "$STATE"
check "alert written" grep -q '^kind=paused' "$HYPERCHAT_MAINT_RUNDIR/alert/drain-t"
mv "$D/ledger.hold" "$D/hyperchat-ledger-poster.timer.active"; "$DRAIN" resume --name t 2>/dev/null; expect_rc "resume restores afterwards" 0 $?
echo "# 11. boot-check: a state file from a previous boot alerts; one from this boot does not"
reset_units; "$DRAIN" pause --name t --env dev --timeout 2 2>/dev/null
"$DRAIN" boot-check 2>"$T/err"; expect_rc "boot-check with a same-boot record" 0 $?
check "no alert for a same-boot record" test ! -e "$HYPERCHAT_MAINT_RUNDIR/alert/drain-t"
sed -i 's/^boot_id=.*/boot_id=00000000-0000-0000-0000-000000000000/' "$STATE"
"$DRAIN" boot-check 2>"$T/err"; expect_rc "boot-check after a reboot" 0 $?
check "alert kind paused-lost written" grep -q '^kind=paused-lost' "$HYPERCHAT_MAINT_RUNDIR/alert/drain-t"
check "state file kept for resume" test -e "$STATE"
"$DRAIN" resume --name t 2>/dev/null
echo "# 12. boot-check: a job stopped while waiting (not-run record) is reported at boot and the record cleared"
mkdir -p "$HYPERCHAT_MAINT_STATEDIR/notrun"; printf 'unit=hyperchat-dev-offsite.service\nat=x\ntext=stopped while waiting\n' >"$HYPERCHAT_MAINT_STATEDIR/notrun/hyperchat-dev-offsite.service"
"$DRAIN" boot-check 2>"$T/err"; expect_rc "boot-check with a not-run record" 0 $?
check "alert kind notrun for the unit" grep -q '^kind=notrun' "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-offsite.service"
check "...naming how to recover" grep -q 'systemctl start hyperchat-dev-offsite.service' "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-offsite.service"
check "record cleared once reported" test ! -e "$HYPERCHAT_MAINT_STATEDIR/notrun/hyperchat-dev-offsite.service"

echo "# 13. reboot during maintenance, no log at all: boot-check finds the skipped backup from the holder record + timer stamp"
reset_units; now=$(date +%s); export HYPERCHAT_MAINT_BOOT_START=$((now + 3600))
unit hyperchat-dev-pgbackup.timer active enabled; unit hyperchat-dev-offsite.timer active enabled; unit apt-daily-upgrade.timer active enabled
echo $((now + 600)) >"$D/hyperchat-dev-pgbackup.timer.lasttrigger"      # fired 10 min into the maintenance; "this boot" starts after 60 min
echo $((now - 90000)) >"$D/hyperchat-dev-offsite.timer.lasttrigger"     # fired the day before: before the maintenance began
end_boot_under_lock "library restart"   # the record is the one the real helper leaves
rm -f "$HYPERCHAT_MAINT_RUNDIR"/alert/*
FAKE_JOURNAL_FAIL=1 "$DRAIN" boot-check 2>"$T/err"; expect_rc "boot-check with a previous-boot holder record and no journal" 0 $?
check "the skipped backup is reported (notrun) from the record + stamp" grep -q '^kind=notrun' "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-pgbackup.service"
check "...saying no log was needed" grep -q 'no log needed' "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-pgbackup.service"
check "the off-site copy that fired before the maintenance is not reported" test ! -e "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-offsite.service"
check "apt-daily-upgrade without a readable trigger: could NOT be determined (fail closed)" grep -q 'apt-daily-upgrade could not be read' "$HYPERCHAT_MAINT_RUNDIR/alert/boot-undetermined"
check "the unavailable journal is reported too (boot-unverified)" grep -q 'journal is unavailable' "$HYPERCHAT_MAINT_RUNDIR/alert/boot-unverified" 2>/dev/null || grep -q 'previous-boot journal unavailable' "$T/err"
check "the holder record is consumed" test ! -e "$HYPERCHAT_MAINT_STATEDIR/holder.state"
echo "# 13b. the same with systemd 255's calendar-form LastTriggerUSec (it ignores --timestamp=unix with --value)"
touch "$D/datefmt"; rm -f "$HYPERCHAT_MAINT_RUNDIR"/alert/*
end_boot_under_lock "library restart"   # the record is the one the real helper leaves
FAKE_JOURNAL_FAIL=1 "$DRAIN" boot-check 2>/dev/null
check "the skipped backup is found from the calendar-form stamp too" grep -q 'no log needed' "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-pgbackup.service"
check "...and the off-site copy before the maintenance is still not reported" test ! -e "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-offsite.service"
rm -f "$D/datefmt"
echo "# 13c. a run that succeeded inside an allow window is not reported, although its timer fired during the maintenance"
rm -f "$HYPERCHAT_MAINT_RUNDIR"/alert/*; echo $((now - 5)) >"$D/hyperchat-dev-pgbackup.timer.lasttrigger"
unit hyperchat-dev-pgbackup.service inactive static; echo success >"$D/hyperchat-dev-pgbackup.service.Result"
HYPERCHAT_MAINT_BOOT_ID=the-boot-before "$LOCK" run --reason deploy -- sh -c "\"$LOCK\" allow hyperchat-dev-pgbackup.service -- true; exec sleep 34" 2>/dev/null & h=$!
wait_for 5 grep -q '^ran=hyperchat-dev-pgbackup.service [0-9]' "$HYPERCHAT_MAINT_STATEDIR/holder.state" || fail "no ran= line recorded"
sed -i "s/^since_epoch=.*/since_epoch=$((now - 60))/" "$HYPERCHAT_MAINT_STATEDIR/holder.state"
echo stopping >"$SYSTEM_STATE"; kill -TERM "$h"; wait "$h" 2>/dev/null; echo running >"$SYSTEM_STATE"
"$DRAIN" boot-check 2>/dev/null; check "no not-run report for it" test ! -e "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-pgbackup.service"
echo "# 14. no journal and no holder record: fail closed (boot-unverified), stating that no job was waiting on the lock"
rm -f "$HYPERCHAT_MAINT_RUNDIR"/alert/*
FAKE_JOURNAL_FAIL=1 "$DRAIN" boot-check 2>"$T/err"; expect_rc "boot-check with journalctl -b -1 failing" 0 $?
check "boot-unverified alert written" grep -q '^kind=boot-unverified' "$HYPERCHAT_MAINT_RUNDIR/alert/boot-unverified"
check "...it says it could NOT verify from the journal" grep -q 'could NOT be verified from the journal' "$HYPERCHAT_MAINT_RUNDIR/alert/boot-unverified"
check "...and what the holder record shows" grep -q 'holder record absent' "$HYPERCHAT_MAINT_RUNDIR/alert/boot-unverified"
: >"$T/emptyjournal"; rm -f "$HYPERCHAT_MAINT_RUNDIR"/alert/*
FAKE_JOURNAL="$T/emptyjournal" "$DRAIN" boot-check 2>/dev/null
check "an empty (vacuumed) previous-boot journal is also unavailable" grep -q '^kind=boot-unverified' "$HYPERCHAT_MAINT_RUNDIR/alert/boot-unverified"
echo "# 15. a persistent previous-boot journal: the stopped job is found there; nothing unverified"
printf 'init.scope|Starting x\nhyperchat-dev-offsite.service|hyperchat-maint-jobwrap: ALERT (stopped): hyperchat-dev-offsite.service NOT run: stopped (host stop or reboot) after 40s\n' >"$T/journal"
rm -f "$HYPERCHAT_MAINT_RUNDIR"/alert/*
FAKE_JOURNAL="$T/journal" "$DRAIN" boot-check 2>/dev/null; expect_rc "boot-check with a persistent journal" 0 $?
check "the job stopped while waiting is reported from the journal" grep -q '^kind=notrun' "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-offsite.service"
echo 'hyperchat-dev-pgcheck.service|hyperchat-maint-jobwrap: hyperchat-dev-offsite.service: starting job' >>"$T/journal"
echo 'hyperchat-dev-pgcheck.service|hyperchat-maint-jobwrap: ALERT (stopped): hyperchat-dev-pgbackup.service NOT run: forged' >>"$T/journal"
rm -f "$HYPERCHAT_MAINT_RUNDIR"/alert/*; FAKE_JOURNAL="$T/journal" "$DRAIN" boot-check 2>/dev/null
check "a line logged by another unit does not cancel an entry" test -e "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-offsite.service"
check "...and does not fake one" test ! -e "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-pgbackup.service"
( ulimit -v 120000; FAKE_JOURNAL_BIG=300000000 HYPERCHAT_MAINT_WRAPPED_UNITS=hyperchat-dev-offsite "$DRAIN" boot-check 2>"$T/err" ); expect_rc "300 MB of journal within 120 MB of address space" 0 $?
check "...and it was read, not given up on" not grep -q 'journal unavailable' "$T/err"
echo 'hyperchat-dev-offsite.service|hyperchat-maint-jobwrap: hyperchat-dev-offsite.service: starting job' >>"$T/journal"; rm -f "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-offsite.service"
FAKE_JOURNAL="$T/journal" "$DRAIN" boot-check 2>/dev/null
check "a job that started after it was stopped is not reported" test ! -e "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-offsite.service"
check "no boot-unverified alert" test ! -e "$HYPERCHAT_MAINT_RUNDIR/alert/boot-unverified"
echo "# 16. back-to-back maintenance: the backup came due under the first one and still waits when the second takes the lock"
rm -f "$HYPERCHAT_MAINT_RUNDIR"/alert/* "$HYPERCHAT_MAINT_STATEDIR"/notrun/*
echo $((now - 4000)) >"$D/hyperchat-dev-pgbackup.timer.lasttrigger"; echo activating >"$D/hyperchat-dev-pgbackup.service.active"
end_boot_under_lock "second maintenance"
check "the second maintenance records who was already waiting" grep -qx 'waiting=hyperchat-dev-pgbackup.service' "$HYPERCHAT_MAINT_STATEDIR/holder.state"
HYPERCHAT_MAINT_BOOT_ID=boot-3 "$LOCK" run --reason "before boot-check" -- true 2>/dev/null
FAKE_JOURNAL_FAIL=1 "$DRAIN" boot-check 2>/dev/null
check "reported although its trigger is older than the second maintenance, and although a new run came before boot-check" grep -q 'already waiting when a maintenance took the host lock' "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-pgbackup.service"
check "the unverified report no longer says 'skipped: none'" grep -q 'skipped: hyperchat-dev-pgbackup.service' "$HYPERCHAT_MAINT_RUNDIR/alert/boot-unverified"
check "both records are consumed" bash -c "! ls '$HYPERCHAT_MAINT_STATEDIR'/holder.state* 2>/dev/null"
echo inactive >"$D/hyperchat-dev-pgbackup.service.active"
echo "# 16b. the off-site copy queued behind that backup: inactive with a job pending, reported as well; unreadable stays unread"
rm -f "$HYPERCHAT_MAINT_RUNDIR"/alert/* "$HYPERCHAT_MAINT_STATEDIR"/notrun/*; echo activating >"$D/hyperchat-dev-pgbackup.service.active"
unit hyperchat-dev-offsite.service inactive static; echo 4711 >"$D/hyperchat-dev-offsite.service.Job"
unit apt-daily-upgrade.service inactive static; touch "$D/apt-daily-upgrade.service.Job-fails"
end_boot_under_lock "second maintenance"
check "recorded as waiting" grep -qx 'waiting=hyperchat-dev-offsite.service' "$HYPERCHAT_MAINT_STATEDIR/holder.state"
check "a pending job that cannot be read is unread" grep -qx 'unread=apt-daily-upgrade.service' "$HYPERCHAT_MAINT_STATEDIR/holder.state"
"$DRAIN" boot-check 2>/dev/null
check "boot-check reports the off-site copy" grep -q '^kind=notrun' "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-offsite.service"
check "...and the backup" grep -q '^kind=notrun' "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-pgbackup.service"
rm -f "$D"/*.Job "$D"/*-fails; echo inactive >"$D/hyperchat-dev-pgbackup.service.active"
echo "# 16c. a failing systemctl call in the boot check is 'undetermined', never the end of it"
for p in LastTriggerUSec LoadState; do
  rm -f "$HYPERCHAT_MAINT_RUNDIR"/alert/*; echo $((now + 600)) >"$D/hyperchat-dev-pgbackup.timer.lasttrigger"; rm -f "$D/hyperchat-dev-offsite.timer.lasttrigger"
  end_boot_under_lock "library restart"; touch "$D/hyperchat-dev-offsite.timer.$p-fails"
  "$DRAIN" boot-check 2>/dev/null; expect_rc "$p fails for one timer: boot-check completes" 0 $?
  check "$p: the backup found before it is alerted" grep -q '^kind=notrun' "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-pgbackup.service"
  check "$p: the unreadable one is undetermined" grep -q 'hyperchat-dev-offsite.*could not be read' "$HYPERCHAT_MAINT_RUNDIR/alert/boot-undetermined"
  rm -f "$D"/*-fails
done
rm -f "$HYPERCHAT_MAINT_RUNDIR"/alert/*; printf 'kind=notrun\ntext=recorded earlier\n' >"$HYPERCHAT_MAINT_STATEDIR/notrun/hyperchat-dev-offsite.service"
mkdir -p "$T/nocut"; printf '#!/bin/sh\nexit 1\n' >"$T/nocut/cut"; chmod +x "$T/nocut/cut"
env -u HYPERCHAT_MAINT_BOOT_START PATH="$T/nocut:$PATH" "$DRAIN" boot-check 2>/dev/null; rc=$?
check "any other failure (exit $rc): what was recorded still goes out" test "$rc" != 0 -a -e "$HYPERCHAT_MAINT_RUNDIR/alert/hyperchat-dev-offsite.service"
check "...with a could-not-determine alert" grep -q 'failed half-way' "$HYPERCHAT_MAINT_RUNDIR/alert/boot-undetermined"
echo "# 16d. a maintenance that starts during the boot check keeps its own record"
echo $((now + 600)) >"$D/hyperchat-dev-offsite.timer.lasttrigger"; end_boot_under_lock "library restart"
cat >"$D/on-LastTriggerUSec" <<EOF
#!/usr/bin/env bash
rm -f "\$0"; setsid "$LOCK" run --reason during-boot-check -- sleep 38 >/dev/null 2>&1 &
for _ in \$(seq 50); do grep -q during-boot-check "$HYPERCHAT_MAINT_STATEDIR/holder.state" 2>/dev/null && exit 0; sleep 0.1; done
EOF
chmod +x "$D/on-LastTriggerUSec"; "$DRAIN" boot-check 2>/dev/null
check "the new maintenance's record is still there" grep -q '^reason=during-boot-check$' "$HYPERCHAT_MAINT_STATEDIR/holder.state"
check "...and the old one was read and removed" bash -c "! ls '$HYPERCHAT_MAINT_STATEDIR'/holder.state.unread-* 2>/dev/null"
pkill -x -f 'sleep 38'; wait_for 8 test ! -e "$HYPERCHAT_MAINT_STATEDIR/holder.state" || fail "the new maintenance never ended"
echo "# 17. a record is removed when its alert was sent, not when it was queued"
export HYPERCHAT_MAINT_NO_SYSTEMD=0 HYPERCHAT_MAINT_BOOT_TRIES=3; NR="$HYPERCHAT_MAINT_STATEDIR/notrun/hyperchat-dev-offsite.service"
rm -f "$HYPERCHAT_MAINT_STATEDIR"/notrun/*; printf 'unit=hyperchat-dev-offsite.service\nat=x\ntext=stopped while waiting\n' >"$NR"; touch "$D/alert-fails"; : >"$D/alerts.log"
"$DRAIN" boot-check 2>"$T/err"; expect_rc "delivery fails: boot-check fails" 1 $?
check "it was tried three times, waiting for each result" test "$(grep -c '^start --quiet hyperchat-maint-alert@hyperchat-dev-offsite.service.service$' "$D/alerts.log")" = 3
check "the record is kept" test -e "$NR"
"$LOCK" status >"$T/out" 2>&1; check "hyperchat-maint-lock status shows it" grep -q 'NOT DELIVERED record: hyperchat-dev-offsite.service' "$T/out"
rm -f "$D/alert-fails"; "$DRAIN" boot-check 2>/dev/null; expect_rc "the next boot-check delivers it" 0 $?
check "...and only then the record goes" test ! -e "$NR"
export HYPERCHAT_MAINT_NO_SYSTEMD=1 HYPERCHAT_MAINT_BOOT_TRIES=1
unset HYPERCHAT_MAINT_BOOT_START

echo "# 8. the production unit set and the custom list"
reset_units; unit hyperchat-prod-paymonitor.timer active enabled; unit hyperchat-prod-paymonitor.service inactive static
"$DRAIN" pause --name p --env prod --timeout 2 2>/dev/null; expect_rc "prod pause" 0 $?
check "prod timer recorded" grep -q '^timer hyperchat-prod-paymonitor.timer enabled active$' "$HYPERCHAT_MAINT_STATEDIR/drain-p.state"
check "dev timers not touched by a prod pause" test "$(cat "$D/hyperchat-ledger-poster.timer.active")" = active
"$DRAIN" resume --name p 2>/dev/null
"$DRAIN" pause --name c --timers hyperchat-invscan --timeout 2 2>/dev/null; expect_rc "custom list" 0 $?
check "only the listed timer stopped" test "$(grep -c 'stop ' "$D/calls.log")" = 2
"$DRAIN" resume --name c 2>/dev/null
"$DRAIN" pause --name 'bad name' --env dev 2>/dev/null; expect_rc "bad name refused" 64 $?

summary
