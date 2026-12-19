#!/usr/bin/env bash
# Interlock lock semantics, as any Linux user, against temporary paths: concurrent job starts, lock timeouts, a
# crashed or killed holder, a job child outliving its wrapper, reboot recovery (tmpfs gone), a failed maintenance
# command, deadlock avoidance (allow marker, environment, stale marker), unsafe lock files, lock order, busy refusal,
# signal forwarding, --job-timeout, status exit codes, notifier dry runs. Run: bash deploy/maint/tests/test_lock.sh
# shellcheck source=lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
U=test-job.service
cd "$T" || exit 1

echo "# 1. a maintenance command runs under both locks, files are created safely, markers are cleaned"
"$LOCK" run --reason "test one" -- sh -c 'test -s "$HYPERCHAT_MAINT_RUNDIR/holder" && test -n "$HYPERCHAT_MAINT_LOCK_PID"'; expect_rc "run creates holder and env" 0 $?
check "lock file root-only mode" test "$(stat -c %a "$HYPERCHAT_MAINT_LOCK")" = 600
check "jobs lock root-only without the group" test "$(stat -c %a "$HYPERCHAT_MAINT_JOBS_LOCK")" = 600
check "holder record removed after the command" test ! -e "$HYPERCHAT_MAINT_RUNDIR/holder"
check "persistent holder record removed after the command" test ! -e "$HYPERCHAT_MAINT_STATEDIR/holder.state"
"$LOCK" run -- sh -c 'grep -q "^since_epoch=[0-9]" "$HYPERCHAT_MAINT_STATEDIR/holder.state" && grep -q "^boot_id=" "$HYPERCHAT_MAINT_STATEDIR/holder.state"'; expect_rc "persistent holder record (boot id, since) exists while the lock is held" 0 $?
check "lock free afterwards" not exclusive_held "$HYPERCHAT_MAINT_LOCK"
"$LOCK" status --quiet; expect_rc "status --quiet free" 0 $?

echo "# 2. a failed maintenance operation: its exit status is returned, the lock is released, nothing is left behind"
"$LOCK" run -- sh -c "\"$LOCK\" allow $U -- sh -c 'exit 3'" 2>/dev/null; expect_rc "command's exit status propagates (through allow too)" 3 $?
check "allow marker removed after failure" test ! -e "$HYPERCHAT_MAINT_RUNDIR/allow/$U"
check "holder record removed after failure" test ! -e "$HYPERCHAT_MAINT_RUNDIR/holder"
check "lock free after failure" not exclusive_held "$HYPERCHAT_MAINT_LOCK"

echo "# 3. concurrent job starts never block each other"
t0=$(date +%s)
for i in 1 2 3 4 5; do "$WRAP" --unit "job$i.service" --wait 10 -- sleep 1.5 2>/dev/null & done
sleep 0.7; n=$(shared_count "$HYPERCHAT_MAINT_LOCK"); wait
check "five jobs held the shared lock at once (saw $n)" test "$n" -ge 4
check "five 1.5 s jobs finished in under 4 s" test $(( $(date +%s) - t0 )) -lt 4

echo "# 4. lock timeout: a job due during maintenance waits, alerts, and exits 73 (retry) instead of running"
"$LOCK" run --reason "long maintenance" -- sleep 60 2>/dev/null & holder=$!
wait_for 3 exclusive_held "$HYPERCHAT_MAINT_LOCK" || fail "holder never took the lock"
marker="$T/job-ran"; rm -f "$marker"
"$WRAP" --unit "$U" --wait 2 --alert-every 1 -- touch "$marker" 2>"$T/wrap.err"; expect_rc "wrapper gives up after --wait" 73 $?
check "job did NOT run" test ! -e "$marker"
check "a 'waiting' alert was logged first" grep -q 'ALERT (waiting)' "$T/wrap.err"
check "final alert is 'exhausted'" grep -q '^kind=exhausted' "$HYPERCHAT_MAINT_RUNDIR/alert/$U"
check "alert text names the holder's reason" grep -q 'reason=long maintenance' "$HYPERCHAT_MAINT_RUNDIR/alert/$U"
check "wrapper logged the wait" grep -q 'waiting up to 2s' "$T/wrap.err"
"$LOCK" status --quiet; expect_rc "status --quiet held" 1 $?
"$LOCK" status >"$T/status.out"; grep -q 'EXCLUSIVE held' "$T/status.out"; expect_rc "status names the exclusive holder" 0 $?

echo "# 4c. a waiting job that is stopped (host stop or reboot) says so before it dies"
"$WRAP" --unit "$U" --wait forever --alert-every 30 -- touch "$T/stopped-ran" 2>"$T/wrap.err" & wj=$!
sleep 1; kill -TERM "$wj"; wait "$wj" 2>/dev/null; rc=$?
expect_rc "wrapper exits 143 on SIGTERM while waiting" 143 "$rc"
check "job did not run" test ! -e "$T/stopped-ran"
check "a 'stopped' alert was written" grep -q '^kind=stopped' "$HYPERCHAT_MAINT_RUNDIR/alert/$U"
check "a persistent not-run record was written" grep -q "^unit=$U" "$HYPERCHAT_MAINT_STATEDIR/notrun/$U"
echo "# 4d. the same when the stop signal reaches flock first (systemd signals the whole cgroup)"
rm -f "$HYPERCHAT_MAINT_RUNDIR/alert/$U" "$HYPERCHAT_MAINT_STATEDIR/notrun/$U"
setsid "$WRAP" --unit "$U" --wait forever --alert-every 30 -- touch "$T/stopped-ran" 2>"$T/wrap.err" & wj=$!
sleep 1; kill -TERM -- "-$wj" 2>/dev/null || kill -TERM "$wj"; wait "$wj" 2>/dev/null; rc=$?
expect_rc "wrapper exits 143 when its whole process group is signalled" 143 "$rc"
check "a 'stopped' alert was written" grep -q '^kind=stopped' "$HYPERCHAT_MAINT_RUNDIR/alert/$U"
check "a not-run record was written" test -e "$HYPERCHAT_MAINT_STATEDIR/notrun/$U"
echo "# 4e. flock dies in another way: retried; failing for good is an alert and a not-run record, never only a log line"
mkdir -p "$T/badflock"; printf '#!/bin/sh\ncase "$*" in *"-s -w"*) n=$(cat "$T_N" 2>/dev/null || echo 0); n=$((n+1)); echo $n >"$T_N"; [ $n -le "$T_FAILS" ] && kill -9 $$ ;; esac\nexec %s "$@"\n' "$(command -v flock)" >"$T/badflock/flock"; chmod +x "$T/badflock/flock"
export T_N="$T/flock-n"; rm -f "$T_N" "$HYPERCHAT_MAINT_STATEDIR/notrun/$U"
T_FAILS=99 PATH="$T/badflock:$PATH" "$WRAP" --unit "$U" --wait forever -- touch "$T/bad-ran" 2>"$T/wrap.err"; expect_rc "five failures in a row: exit 73" 73 $?
check "job did not run" test ! -e "$T/bad-ran"
check "a 'failed' alert was written" grep -q '^kind=failed' "$HYPERCHAT_MAINT_RUNDIR/alert/$U"
check "a not-run record was written" grep -q 'flock status 137' "$HYPERCHAT_MAINT_STATEDIR/notrun/$U"
kill "$holder" 2>/dev/null; wait "$holder" 2>/dev/null; rm -f "$T_N"
T_FAILS=2 PATH="$T/badflock:$PATH" "$WRAP" --unit "$U" --wait forever -- touch "$T/bad-ran" 2>/dev/null; expect_rc "two failures, then the lock: the job runs" 0 $?
check "...and its not-run record is settled" test ! -e "$HYPERCHAT_MAINT_STATEDIR/notrun/$U"
"$LOCK" run --reason "long maintenance" -- sleep 60 2>/dev/null & holder=$!
wait_for 3 exclusive_held "$HYPERCHAT_MAINT_LOCK" || fail "holder never took the lock"
echo "# 4f. without a writable detail directory the alert instance carries the kind: an old detail file is never repeated"
cp "$T/bin/systemctl" "$T/bin/systemctl.keep"; printf '#!/bin/sh\necho "$*" >>"%s"\n' "$T/sc.log" >"$T/bin/systemctl"
HYPERCHAT_MAINT_RUNDIR=/proc/none HYPERCHAT_MAINT_NO_SYSTEMD=0 "$WRAP" --unit "$U" --wait 2 --alert-every 1 -- true 2>/dev/null
check "started as KIND:UNIT" grep -q "start --no-block hyperchat-maint-alert@waiting:$U.service" "$T/sc.log"
mv "$T/bin/systemctl.keep" "$T/bin/systemctl"; mkdir -p "$T/cred"; echo '# no details' >"$T/cred/detail.txt"; echo '# not configured' >"$T/cred/notify.curl"
check "the notifier words it from the name" bash -c "CREDENTIALS_DIRECTORY='$T/cred' '$NOTIFY' stopped:hyperchat-dev-pgbackup.service | grep -q '^message: .DEV. .maintenance interlock. job NOT RUN, stopped while waiting: hyperchat-dev-pgbackup.service'"
echo "# 5. busy refusal: maintenance that cannot get the lock in time changes nothing and exits 70"
"$LOCK" run --wait 1 -- touch "$T/maint-ran" 2>"$T/lock.err"; expect_rc "second maintenance refused" 70 $?
check "refused maintenance did not run" test ! -e "$T/maint-ran"
check "refused maintenance did not replace the holder record" grep -q 'reason=long maintenance' "$HYPERCHAT_MAINT_RUNDIR/holder"
"$LOCK" run --allow "$U" -- true 2>/dev/null; expect_rc "run --allow is gone (scoped allow replaces it)" 64 $?
check "refusal names the existing holder" grep -q 'exclusive holder record' "$T/lock.err"
kill "$holder" 2>/dev/null; wait "$holder" 2>/dev/null; pkill -x sleep -P 1 2>/dev/null; sleep 0.3

echo "# 5b. --wait forever: retry until done, alerting every interval, running the moment the lock is free"
"$LOCK" run --reason "short maintenance" -- sleep 3 2>/dev/null & h2=$!
wait_for 3 bash -c 'test -s "$HYPERCHAT_MAINT_RUNDIR/holder"' || true
"$WRAP" --unit forever.service --wait forever --alert-every 1 -- touch "$T/forever-ran" 2>"$T/wrap.err"; expect_rc "forever job completed after the holder released" 0 $?
check "...it ran" test -e "$T/forever-ran"
check "...after at least one 'waiting' alert" grep -q 'ALERT (waiting)' "$T/wrap.err"
check "...and logged the unbounded wait" grep -q 'until the lock is free' "$T/wrap.err"
wait "$h2" 2>/dev/null
echo "# 6. a crashed holder releases the lock; a child that outlives it keeps it until the child ends"
"$LOCK" run --reason crash -- sleep 30 2>/dev/null & holder=$!
wait_for 3 exclusive_held "$HYPERCHAT_MAINT_LOCK" || fail "holder never took the lock"
wait_for 3 pgrep -P "$holder" -x sleep >/dev/null || fail "the maintenance child never started"   # the lock is taken before the child exists
child=$(pgrep -P "$holder" -x sleep | head -1)
kill -9 "$holder"; wait "$holder" 2>/dev/null
sleep 0.3
check "lock still held while the maintenance child runs" exclusive_held "$HYPERCHAT_MAINT_LOCK"
"$LOCK" status >"$T/status.out"; grep -q 'STALE' "$T/status.out"; expect_rc "status marks the holder record stale" 0 $?
kill -9 "$child" 2>/dev/null; sleep 0.3
check "lock released when the last process is gone" not exclusive_held "$HYPERCHAT_MAINT_LOCK"
"$WRAP" --unit "$U" --wait 2 -- true 2>/dev/null; expect_rc "a job runs right away after the crash" 0 $?
"$LOCK" run -- true 2>/dev/null; expect_rc "maintenance runs again, replacing the stale record" 0 $?

echo "# 7. reboot recovery: the tmpfs files are gone; nothing stale survives, the job still runs, maintenance recreates"
rm -rf "$T/lock" "$T/run"; mkdir -p "$T/lock" "$T/run"
"$WRAP" --unit "$U" --wait 2 -- true 2>"$T/wrap.err"; expect_rc "job runs without a lock file (fail open, loud)" 0 $?
check "missing lock is reported as an alert" grep -q 'ALERT (missing-lock)' "$T/wrap.err"
"$LOCK" status --quiet; expect_rc "status --quiet missing" 2 $?
"$LOCK" run -- true 2>/dev/null; expect_rc "maintenance recreates the files" 0 $?
check "lock file recreated root-only" test "$(stat -c %a "$HYPERCHAT_MAINT_LOCK")" = 600

echo "# 8. deadlock avoidance: the holder's own units run inside its lock only while it allows them; others wait"
NOENV=("$T/bin/as-unit")
"$LOCK" run -- "$LOCK" allow "$U" -- "${NOENV[@]}" "$WRAP" --unit "$U" --wait 2 -- true 2>"$T/wrap.err"; expect_rc "allowed unit runs inside the lock" 0 $?
check "...via the allow marker" grep -q 'allow marker' "$T/wrap.err"
check "...marker removed when the allow window closed" test ! -e "$HYPERCHAT_MAINT_RUNDIR/allow/$U"
"$LOCK" run -- "$WRAP" --unit "$U" --wait 2 -- true 2>"$T/wrap.err"; expect_rc "a direct child of the holder runs (environment)" 0 $?
check "...via the environment" grep -q 'environment' "$T/wrap.err"
"$LOCK" run -- "$LOCK" allow other.service -- "${NOENV[@]}" "$WRAP" --unit "$U" --wait 1 -- true 2>/dev/null; expect_rc "a unit not allowed waits and gives up (73 inside the holder)" 73 $?
"$LOCK" run -- sh -c "\"$LOCK\" allow $U -- true; \"$T/bin/as-unit\" \"$WRAP\" --unit $U --wait 1 -- true" 2>/dev/null; expect_rc "the same unit OUTSIDE the allow window waits again (a timer-fired run mid-maintenance)" 73 $?
"$LOCK" run -- sh -c "\"$LOCK\" allow $U -- sleep 30 & sleep 0.5; kill -9 \$!; true" 2>/dev/null
check "a marker left by a killed allow is removed when the run ends" test ! -e "$HYPERCHAT_MAINT_RUNDIR/allow/$U"
"$LOCK" allow "$U" -- true 2>/dev/null; expect_rc "allow outside a run is refused" 71 $?
"$LOCK" run -- sh -c "HYPERCHAT_MAINT_LOCK_PID=2147483000 \"$LOCK\" allow $U -- true" 2>/dev/null; expect_rc "allow with a forged holder pid is refused" 71 $?
mkdir -p "$HYPERCHAT_MAINT_RUNDIR/allow"; printf 'pid=%s\nstart=1\n' 2147483000 >"$HYPERCHAT_MAINT_RUNDIR/allow/$U"
"$WRAP" --unit "$U" --wait 2 -- true 2>"$T/wrap.err"; expect_rc "stale marker (dead pid) is ignored, job runs normally" 0 $?
check "...and said so" grep -q 'stale allow marker' "$T/wrap.err"
"$LOCK" run -- "${NOENV[@]}" "$WRAP" --unit "$U" --wait 1 -- true 2>/dev/null; expect_rc "stale marker gives no bypass under a real holder" 73 $?
rm -f "$HYPERCHAT_MAINT_RUNDIR/allow/$U"

echo "# 8b. the unit is ALREADY waiting when the holder allows it (the 02:00 run, joined by the kit's systemctl start)"
rm -f "$T/joined"
"$LOCK" run --reason kit -- sh -c "until [ -e '$T/go' ]; do sleep 0.1; done; \"$LOCK\" allow $U -- sh -c 'n=0; until [ -e $T/joined ]; do n=\$((n+1)); [ \$n -lt 80 ] || exit 9; sleep 0.1; done'" 2>/dev/null & holder=$!
wait_for 3 exclusive_held "$HYPERCHAT_MAINT_LOCK" || fail "holder never took the lock"
"$WRAP" --unit "$U" --wait forever -- touch "$T/joined" 2>"$T/wrap.err" & wj=$!
wait_for 5 grep -q 'maintenance holds the lock' "$T/wrap.err"; touch "$T/go"
wait "$holder"; expect_rc "the holder's allowed start completes" 0 $?
wait "$wj"; expect_rc "the job that was already waiting ran" 0 $?
check "...inside the lock, via the marker" grep -q 'inside the maintenance lock.*allow marker' "$T/wrap.err"
echo "# 8c. env -i or sudo inside the held lock: the process tree identifies the holder"
DROP=(env -u HYPERCHAT_MAINT_LOCK_PID -u HYPERCHAT_MAINT_LOCK_START)
"$LOCK" run -- "${DROP[@]}" "$WRAP" --unit "$U" --wait 3 -- true 2>"$T/wrap.err"; expect_rc "a direct child without the variables runs" 0 $?
check "...via the process tree" grep -q 'process tree' "$T/wrap.err"
"$LOCK" run -- "${DROP[@]}" "$LOCK" allow "$U" -- "${NOENV[@]}" "$WRAP" --unit "$U" --wait 3 -- true 2>/dev/null; expect_rc "allow works without the variables too" 0 $?

echo "# 8d. a stale marker hides neither the environment nor the process tree, and the next run clears it"
STALE="$HYPERCHAT_MAINT_RUNDIR/allow/$U"; stale="printf 'pid=2147483000\\nstart=1\\n' >$STALE"
"$LOCK" run -- sh -c "$stale; \"$WRAP\" --unit $U --wait 3 -- true" 2>"$T/wrap.err"; expect_rc "stale marker, valid environment: runs" 0 $?
check "...via the environment" grep -q 'held by pid [0-9]*, environment' "$T/wrap.err"
"$LOCK" run -- sh -c "$stale; env -u HYPERCHAT_MAINT_LOCK_PID -u HYPERCHAT_MAINT_LOCK_START \"$WRAP\" --unit $U --wait 3 -- true" 2>"$T/wrap.err"; expect_rc "stale marker, no environment: runs" 0 $?
check "...via the process tree" grep -q 'held by pid [0-9]*, process tree' "$T/wrap.err"
HYPERCHAT_MAINT_LOCK_PID=2147483000 HYPERCHAT_MAINT_LOCK_START=1 "$LOCK" run -- sh -c "HYPERCHAT_MAINT_LOCK_PID=2147483000 \"$WRAP\" --unit $U --wait 3 -- true" 2>/dev/null; expect_rc "stale environment falls through to the process tree" 0 $?
"$LOCK" run -- sh -c "$stale; \"$LOCK\" allow $U -- sleep 36 & sleep 1; kill -9 \$! \$PPID; pkill -x -f 'sleep 36'" 2>/dev/null; sleep 0.5
check "run and allow both killed outright: the marker is left behind" test -e "$STALE"
"$LOCK" run -- test ! -e "$STALE" 2>/dev/null; expect_rc "the next run starts without it" 0 $?
echo "# 8e. the marker appears and vanishes while the wrapper looks: the job survives it"
"$LOCK" run -- sh -c "i=0; while [ \$i -lt 600 ]; do $stale; rm -f $STALE; i=\$((i+1)); done" 2>/dev/null & holder=$!
wait_for 3 exclusive_held "$HYPERCHAT_MAINT_LOCK"
HYPERCHAT_MAINT_JOB_POLL=0.01 "$WRAP" --unit "$U" --wait forever -- true 2>/dev/null; expect_rc "the job ran after the lock was released" 0 $?
wait "$holder"; mkdir -p "$STALE"   # reading it fails although it exists: the narrowest form of the same race
"$LOCK" run -- "${DROP[@]}" "$WRAP" --unit "$U" --wait 3 -- true 2>/dev/null; expect_rc "an unreadable marker is no marker" 0 $?
rmdir "$STALE"
echo "# 8f. the wrapper never dies silently before the job starts"
D8="$HYPERCHAT_MAINT_RUNDIR/alert"; N8="$HYPERCHAT_MAINT_STATEDIR/notrun"
rm -f "$D8"/* "$N8"/*; "$WRAP" --unit "$U" --wait soon -- true 2>/dev/null; expect_rc "a bad option" 64 $?
check "...alert and record" test "$(grep -l 'ended unexpectedly (status 64)' "$D8/$U" "$N8/$U" | wc -l)" = 2
rm -f "$D8"/* "$N8"/*; "$WRAP" --unit "$U" --wait 3 -- /no/such/command 2>/dev/null; expect_rc "a command that cannot be executed" 127 $?
check "...alert and record" test "$(grep -l 'ended unexpectedly (status 127)' "$D8/$U" "$N8/$U" | wc -l)" = 2
printf '#!/no/such/interpreter\n' >"$T/badexec"; chmod +x "$T/badexec"
rm -f "$D8"/* "$N8"/*; "$WRAP" --unit "$U" --wait 3 -- "$T/badexec" 2>/dev/null; rc=$?
check "an exec that fails (exit $rc): alert and record" test "$(grep -l 'ended unexpectedly' "$D8/$U" "$N8/$U" | wc -l)" = 2 -a "$rc" != 0
rm -f "$D8"/* "$N8"/*; "$WRAP" --unit "$U" --wait 3 -- sh -c 'exit 5' 2>/dev/null; expect_rc "a job that ran and failed is not the wrapper's death" 5 $?
check "...no alert, no record" test ! -e "$D8/$U" -a ! -e "$N8/$U"
cp "$T/bin/systemctl" "$T/bin/systemctl.keep"; printf '#!/bin/sh\necho "$*" >>"%s"\n' "$T/lib.log" >"$T/bin/systemctl"
HYPERCHAT_MAINT_LIB=/no/lib "$WRAP" --unit "$U" --wait 3 -- true 2>/dev/null; expect_rc "the library is missing" 73 $?
check "...alert by name" grep -q "hyperchat-maint-alert@failed:$U.service" "$T/lib.log"
mv "$T/bin/systemctl.keep" "$T/bin/systemctl"

echo "# 9. unsafe lock files are refused by both sides"
chmod 666 "$HYPERCHAT_MAINT_LOCK"
"$WRAP" --unit "$U" --wait 1 -- touch "$T/ran-unsafe" 2>/dev/null; expect_rc "wrapper refuses a world-writable lock" 73 $?
check "job did not run on an unsafe lock" test ! -e "$T/ran-unsafe"
check "a 'refused' alert was written" grep -q '^kind=refused' "$HYPERCHAT_MAINT_RUNDIR/alert/$U"
"$LOCK" run -- true 2>/dev/null; expect_rc "maintenance refuses a world-writable lock" 71 $?
chmod 600 "$HYPERCHAT_MAINT_LOCK"
mv "$HYPERCHAT_MAINT_LOCK" "$T/elsewhere"; ln -s "$T/elsewhere" "$HYPERCHAT_MAINT_LOCK"
"$LOCK" run -- true 2>/dev/null; expect_rc "maintenance refuses a symlink" 71 $?
"$WRAP" --unit "$U" --wait 1 -- true 2>/dev/null; expect_rc "wrapper refuses a symlink" 73 $?
rm -f "$HYPERCHAT_MAINT_LOCK"; mv "$T/elsewhere" "$HYPERCHAT_MAINT_LOCK"

echo "# 10. lock order: a service-user job holding the jobs lock makes maintenance wait on the SECOND lock and release the first"
"$WRAP" --unit rates.service --class user --wait 5 -- sleep 30 2>/dev/null & uj=$!
wait_for 3 shared_at_least "$HYPERCHAT_MAINT_JOBS_LOCK" 1 || fail "user job never took the jobs lock"
"$LOCK" run --wait 1 -- true 2>/dev/null; expect_rc "maintenance refused while a user job runs" 70 $?
check "first lock released after the refusal" not exclusive_held "$HYPERCHAT_MAINT_LOCK"
"$WRAP" --unit root-job.service --class root --wait 1 -- true 2>/dev/null; expect_rc "root jobs are not blocked by a user job" 0 $?
kill "$uj" 2>/dev/null; pkill -P "$uj" 2>/dev/null; wait "$uj" 2>/dev/null

echo "# 11. stdin and signals: the command keeps stdin; SIGTERM (and SIGINT, as TERM) reach the command; the lock is released"
check "stdin reaches the command" test "$(echo hello | "$LOCK" run -- cat 2>/dev/null)" = hello
# a background job of this test shell would ignore SIGINT itself; timeout delivers it to a foreground helper instead
timeout --preserve-status -s INT 1 "$LOCK" run -- sleep 31 2>/dev/null; rc=$?
check "helper exits non-zero after SIGINT (got $rc)" test "$rc" -ne 0
sleep 0.3; check "no sleep child survives SIGINT" bash -c "! pgrep -xf 'sleep 31' >/dev/null 2>&1"
"$LOCK" run -- sleep 30 2>/dev/null & holder=$!
wait_for 3 exclusive_held "$HYPERCHAT_MAINT_LOCK" || fail "holder never took the lock"
kill -TERM "$holder"; wait "$holder" 2>/dev/null; rc=$?
check "helper exits non-zero after SIGTERM (got $rc)" test "$rc" -ne 0
sleep 0.3; check "no sleep child survives" bash -c "! pgrep -P $holder >/dev/null 2>&1"
check "lock released after SIGTERM" not exclusive_held "$HYPERCHAT_MAINT_LOCK"

echo "# 11b. an orderly reboot: the holder record survives SIGTERM and 'run -- systemctl reboot', and no waiting job starts"
REC="$HYPERCHAT_MAINT_STATEDIR/holder.state"; rm -f "$REC"
"$LOCK" run -- sleep 32 2>/dev/null & holder=$!; wait_for 3 test -s "$REC"; kill -TERM "$holder"; wait "$holder" 2>/dev/null
check "SIGTERM on a running host: the record is removed" test ! -e "$REC"
end_boot_under_lock "library restart"
check "SIGTERM during a shutdown: the record stays" grep -q '^boot_id=the-boot-before$' "$REC"
for how in stopping preparing; do   # systemd already stopping; or logind still delaying the reboot for an inhibitor
  rm -f "$REC" "$T/rebooted"; [ $how = stopping ] && reboot="echo stopping >$SYSTEM_STATE" || reboot="touch $T/preparing"
  "$LOCK" run --reason reboot -- sh -c "sleep 1.5; $reboot; touch $T/rebooted" 2>/dev/null & holder=$!
  wait_for 3 exclusive_held "$HYPERCHAT_MAINT_LOCK"; "$WRAP" --unit reboot-job.service --wait forever -- touch "$T/mid-dump" 2>/dev/null & wj=$!
  wait_for 5 test -e "$T/rebooted"; sleep 2.5
  check "$how: the command returned, the lock is still held" exclusive_held "$HYPERCHAT_MAINT_LOCK"
  kill -TERM "$holder"; wait "$holder" 2>/dev/null   # the holder goes first: the waiting job is granted the lock mid-shutdown
  wait "$wj"; expect_rc "$how: the waiting job does not start, it reports itself not run" 143 $?
  check "$how: ...really not started" test ! -e "$T/mid-dump"
  check "$how: the record stays" test -s "$REC"
  echo running >"$SYSTEM_STATE"; rm -f "$T/preparing"
done
echo "# 11c. 'down' once seen stays down while nothing answers any more; only 'up' (a cancelled reboot) ends it"
rm -f "$REC" "$T/mid-dump"
"$LOCK" run --reason reboot -- sh -c "sleep 1.5; echo stopping >$SYSTEM_STATE" 2>/dev/null & holder=$!
wait_for 3 exclusive_held "$HYPERCHAT_MAINT_LOCK"; "$WRAP" --unit reboot-job.service --wait forever -- touch "$T/mid-dump" 2>/dev/null & wj=$!
wait_for 8 test -e "$HYPERCHAT_MAINT_RUNDIR/going-down" || fail "down was never noticed"
echo unknown >"$SYSTEM_STATE"; sleep 2.5
check "down, then unknown: the lock is still held" exclusive_held "$HYPERCHAT_MAINT_LOCK"
check "...and the record is there" test -s "$REC"
kill -TERM "$holder"; wait "$holder" 2>/dev/null; wait "$wj"; expect_rc "the waiting job is granted the lock, asks, gets unknown, and does not start" 143 $?
check "...really not started" test ! -e "$T/mid-dump"
check "the record stays although the last answer was unknown" test -s "$REC"
rm -f "$REC" "$HYPERCHAT_MAINT_RUNDIR/going-down"
"$LOCK" run -- sleep 35 2>/dev/null & holder=$!; wait_for 3 test -s "$REC"; kill -TERM "$holder"; wait "$holder" 2>/dev/null
check "signalled, and unknown from the start: taken as down too" test -s "$REC" -a -e "$HYPERCHAT_MAINT_RUNDIR/going-down"
echo running >"$SYSTEM_STATE"
"$LOCK" run -- sh -c "echo stopping >$SYSTEM_STATE" 2>/dev/null & holder=$!
wait_for 5 grep -q stopping "$SYSTEM_STATE"; sleep 1.5; check "reboot queued: held" exclusive_held "$HYPERCHAT_MAINT_LOCK"
echo running >"$SYSTEM_STATE"; wait "$holder"; expect_rc "reboot cancelled: the run ends" 0 $?
check "...record and down marker are gone" test ! -e "$REC" -a ! -e "$HYPERCHAT_MAINT_RUNDIR/going-down"
echo "# 11d. logind does not answer while systemd still says running: unknown, so the record is kept"
rm -f "$REC"; touch "$T/busctl-fails"
"$LOCK" run --reason reboot -- true 2>/dev/null
check "not signalled: the record stays" test -s "$REC"
check "...and without a signal nothing is marked as going down" test ! -e "$HYPERCHAT_MAINT_RUNDIR/going-down"
rm -f "$REC"; "$LOCK" run -- sleep 37 2>/dev/null & holder=$!; wait_for 3 test -s "$REC"; kill -TERM "$holder"; wait "$holder" 2>/dev/null
check "signalled: the record stays and the host is taken as going down" test -s "$REC" -a -e "$HYPERCHAT_MAINT_RUNDIR/going-down"
touch -d '-31 minutes' "$HYPERCHAT_MAINT_RUNDIR/going-down"
"$LOCK" run -- sleep 1.5 2>/dev/null & holder=$!; wait_for 3 exclusive_held "$HYPERCHAT_MAINT_LOCK"
"$WRAP" --unit "$U" --wait forever -- true 2>/dev/null; expect_rc "a marker older than any shutdown does not refuse jobs for good" 0 $?
wait "$holder"; rm -f "$T/busctl-fails" "$REC"; "$LOCK" run -- true 2>/dev/null
check "logind answers again: the next run leaves no record" test ! -e "$REC"

echo "# 12. --job-timeout bounds the job, not the wait"
"$WRAP" --unit "$U" --wait 1 --job-timeout 1 -- sleep 5 2>/dev/null; expect_rc "job killed by timeout" 124 $?

echo "# 13. the notifier renders every kind without sending"
n=$("$NOTIFY" --dry-run-all | grep -c '\[maintenance interlock\]'); check "dry-run-all prints 14 messages (got $n)" test "$n" = 14
echo "# 15. the install pre-check in repository mode agrees with the shipped files"
bash "$MAINT/hyperchat-maint-install-check" --repo "$MAINT/../.." >"$T/check.out" 2>&1; rc=$?
grep -v '^INFO\|^PASS\|^==\|^RESULT' "$T/check.out" | sed 's/^/    /'
expect_rc "install-check --repo passes (RESULT PASS)" 0 "$rc"
check "...and it checks the backup script's self-wrap" grep -q 'PASS .*re-runs itself through the wrapper' "$T/check.out"
"$NOTIFY" --dry-run "$HYPERCHAT_MAINT_RUNDIR/alert/$U" | grep -q 'job NOT run, lock file unsafe'; expect_rc "dry-run renders a real detail file" 0 $?
"$NOTIFY" --dry-run | grep -q '^\[DEV\] \[maintenance interlock\] job DELAYED by maintenance: hyperchat-dev-pgbackup.service'; expect_rc "sample message is labelled DEV" 0 $?

echo "# 14. hyperchat-pgbackup.sh re-runs itself through the wrapper (the monitor pins its unit, so no drop-in)"
PGB="$MAINT/../backup/hyperchat-pgbackup.sh"
HYPERCHAT_BACKUP_ENV=dev HYPERCHAT_BACKUP_RUN_AS=nobody HYPERCHAT_MAINT_JOBWRAP="$WRAP" bash "$PGB" 2>"$T/pgb.err"; rc=$?
check "script went through the wrapper as hyperchat-dev-pgbackup.service (then stopped at its own checks, exit $rc)" grep -q 'hyperchat-dev-pgbackup.service: starting job' "$T/pgb.err"
check "...and the backup logic itself ran after the wrapper" grep -q 'backup refused' "$T/pgb.err"
HYPERCHAT_BACKUP_ENV=prod HYPERCHAT_BACKUP_RUN_AS=nobody HYPERCHAT_MAINT_JOBWRAP="$WRAP" bash "$PGB" 2>"$T/pgb.err" || true
check "production env names hyperchat-pgbackup.service" grep -q 'hyperchat-pgbackup.service: starting job' "$T/pgb.err"
HYPERCHAT_BACKUP_ENV=dev HYPERCHAT_BACKUP_RUN_AS=nobody HYPERCHAT_MAINT_JOBWRAP="$WRAP" HYPERCHAT_MAINT_WRAPPED=1 bash "$PGB" 2>"$T/pgb.err" || true
check "already wrapped: no second wrapper" not grep -q 'starting job' "$T/pgb.err"
cp "$PGB" "$T/pgb-plain.sh"; chmod 0644 "$T/pgb-plain.sh"
HYPERCHAT_BACKUP_ENV=dev HYPERCHAT_BACKUP_RUN_AS=nobody HYPERCHAT_MAINT_JOBWRAP="$WRAP" bash "$T/pgb-plain.sh" 2>"$T/pgb.err"; rc=$?
check "a copy that is not executable runs through the wrapper too (exit $rc, not 126)" test "$rc" = 2
HYPERCHAT_BACKUP_ENV=test HYPERCHAT_MAINT_JOBWRAP="$WRAP" bash "$PGB" 2>"$T/pgb.err" || true
check "test runs never go through the wrapper" not grep -q 'starting job' "$T/pgb.err"
HYPERCHAT_BACKUP_ENV=dev HYPERCHAT_BACKUP_RUN_AS=nobody HYPERCHAT_MAINT_JOBWRAP="$T/no-such-wrapper" bash "$PGB" 2>"$T/pgb.err" || true
check "no wrapper installed: the script runs as before" bash -c "! grep -q 'starting job' '$T/pgb.err' && grep -q 'backup refused' '$T/pgb.err'"

echo "# 16. the install check on an installed host asks for the unit's own group, not for /etc/group membership (stubs)"
IC="$T/ic"; mkdir -p "$IC/bin" "$IC/units/hyperchat-rates.service.d"; DI="$IC/units/hyperchat-rates.service.d/50-hyperchat-maint.conf"
cp "$MAINT/dropins/hyperchat-rates.service.d/50-hyperchat-maint.conf" "$DI"
cat >"$IC/bin/systemctl" <<EOF
#!/usr/bin/env bash
case "\$*" in
  *LoadState*) echo loaded ;;
  *"-p User"*) echo nobody ;;
  *SupplementaryGroups*) sed -n 's/^SupplementaryGroups=//p' "$DI" ;;
  cat*) echo "# /etc/systemd/system/x"; cat "$MAINT/../systemd/hyperchat-rates.service" ;;
esac
EOF
printf '#!/bin/sh\nexit 0\n' >"$IC/bin/systemd-analyze"; chmod +x "$IC/bin"/*
ic() { PATH="$IC/bin:$PATH" HYPERCHAT_MAINT_UNITDIR="$IC/units" bash "$MAINT/hyperchat-maint-install-check" 2>&1 | grep 'hyperchat-rates.service:'; }
ic >"$T/ic.out"; check "a user that is no member passes when the drop-in gives the group" bash -c "grep -q 'PASS hyperchat-rates.service: gets group hyperchat-maint' '$T/ic.out' && ! grep -q '^FAIL' '$T/ic.out'"
sed -i '/^SupplementaryGroups=/d' "$DI"; ic >"$T/ic.out"
check "without SupplementaryGroups= it fails" grep -q 'FAIL hyperchat-rates.service: runs as nobody without SupplementaryGroups=hyperchat-maint' "$T/ic.out"

summary
