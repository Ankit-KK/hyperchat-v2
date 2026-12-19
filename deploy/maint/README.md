# Host maintenance interlock

Files for the host-wide maintenance interlock of the analysis `MAINTENANCE-INTERLOCKS-ANALYSIS-20261214` (§4 A-D, §5,
§7), approved by the owner on 2026-12-14 for the repository only. **Nothing here is installed by merging this change.**
Every kit keeps its fixed guard windows (01:10-04:35, 05:05-07:10, 15:50-16:35 UTC) until the interlock has been
installed on DEV, tested with deliberate overlaps there, and the owner has approved replacing the windows.

The problem it solves: the guard windows block about 6 h a day to protect about 20 s of scheduled work, and still
cannot stop a job from *starting* mid-operation (apt's random delay, the hourly rates run). The interlock turns the
question around: a maintenance operation takes one host lock exclusively; every scheduled job takes it shared and
therefore **waits** for a running maintenance instead of starting under it, and a maintenance **waits** for running
jobs instead of interrupting them. Jobs never block each other. Nothing is skipped: backups, off-site copies and security
updates wait until the lock is free, alerting every 30 minutes; the other jobs wait a bounded time and then fail loudly.

## Files

| File | Installed as | Purpose |
|---|---|---|
| `hyperchat-maint-common.sh` | `/usr/local/lib/hyperchat-maint/hyperchat-maint-common.sh` (0644) | shared paths, exit statuses, the safe open, the lock probes, the alert hand-over |
| `hyperchat-maint-lock` | `/usr/local/sbin/hyperchat-maint-lock` (0755) | **exclusive side**: `run [--wait 600] [--reason T] -- COMMAND`; `allow UNIT... -- COMMAND` (inside a run); `status [--quiet]` |
| `hyperchat-maint-jobwrap` | `/usr/local/sbin/hyperchat-maint-jobwrap` (0755) | **shared side**, put in front of a job's `ExecStart` by a drop-in: waits, alerts, exits 73 for a retry, never skips |
| `hyperchat-maint-drain` | `/usr/local/sbin/hyperchat-maint-drain` (0755) | **pause-and-drain** of the continuous financial jobs: `pause`, `resume`, `status`, `alert` |
| `hyperchat-maint-notify` | `/usr/local/sbin/hyperchat-maint-notify` (0755) | words the Discord alert from the detail file; `--dry-run`, `--dry-run-all` send nothing |
| `hyperchat-maint-install-check` | `/usr/local/sbin/hyperchat-maint-install-check` (0755) | read-only verification, before (`--repo DIR`) and after installing |
| `hyperchat-maint-alert@.service` | `/etc/systemd/system/` | the alert unit (DynamicUser sandbox, the same webhook credential as the off-site and pgcheck alerts) |
| `hyperchat-maint-boot-check.service` | `/etc/systemd/system/`, enabled | once per boot: alerts (`paused-lost`) for every pause-and-drain record of a previous boot, whose timers came back at boot, and (`notrun`) for every job the previous boot stopped while it waited for the lock |
| `tmpfiles.d/hyperchat-maint.conf` | `/etc/tmpfiles.d/hyperchat-maint.conf` | recreates the tmpfs files at every boot with the documented owners and modes |
| `dropins/<unit>.service.d/50-hyperchat-maint.conf` | `/etc/systemd/system/<unit>.service.d/50-hyperchat-maint.conf` | one per job under the lock (table below), except pgbackup |
| `../backup/hyperchat-pgbackup.sh` (changed) | `/usr/local/sbin/hyperchat-pgbackup` (0750) | re-runs itself through the wrapper (waits until the lock is free, alert every 30 min): the S0-6 monitor pins the DEV unit's drop-in set, loaded ExecStart and this script's hash, so the lock is taken inside the script and `SCRIPT_SHA` is re-pinned at install |
| `tests/` | not installed | `test_lock.sh`, `test_drain.sh` (any Linux user), `live_systemd.sh` (root, throwaway host), `fake-systemctl`, `lib.sh` |

Tests: `backend/tests/maint/test_maint_interlock.py` (static checks everywhere; the bash suites on Linux; the live
systemd suite under `sudo -n`, i.e. on the CI runners; shellcheck when installed).

## How it works

### The locks (requirement 1, 5)

- `/run/lock/hyperchat-maint.lock`, root:root **0600**: exclusive for maintenance, shared for the jobs that run as
  root (backups, off-site, pgcheck, apt, certbot).
- `/run/lock/hyperchat-maint-jobs.lock`, root:hyperchat-maint **0640**: shared for the jobs that run as a service
  user (`hyperchat` cleanup, `hyperchat-rates`); their drop-ins add `SupplementaryGroups=hyperchat-maint`. Maintenance
  takes it exclusive **after** the first lock, always in that order. A compromised service user can therefore delay
  maintenance (visible in `hyperchat-maint-lock status`, which names every process holding the file), but can never
  block a backup or any other root job. A shared flock needs only read access, which is why the root lock is 0600.
- Both files are kernel flocks on **tmpfs**: a reboot leaves no lock and no stale state; a crashed or killed holder
  releases the lock the moment its last process is gone (the lock belongs to the open file, so a maintenance child
  that outlives the helper keeps it until the child ends, which is the right thing: the maintenance is still running).
- Both sides open the file themselves, refuse a symlink, a non-regular file, a file not owned by root, or one writable
  by group or other, and re-check the inode after opening. `/run/lock` is world-writable (1777) by design, so no
  wrapper ever creates the file: `systemd-tmpfiles` does at boot, and `hyperchat-maint-lock run` does (root, mode first).
  A wrapper that finds no lock file at all runs its job and sends a `missing-lock` alert (no maintenance can hold a
  lock that does not exist; the backup matters more than the interlock); a wrapper that finds an **unsafe** file does
  not run the job, alerts, and exits 73 (start it by hand once the file is fixed).
- `/run/hyperchat-maint/holder` (who holds the exclusive lock: pid, start time, reason, since, command) and
  `/run/hyperchat-maint/allow/<unit>` are written by the root helper into a root-only directory; they are advisory and
  for deadlock avoidance. `/proc/locks` is deliberately **not** used: it hides a lock whose acquiring process has
  exited, which every `flock <fd>` lock is. The state of a lock is read with two non-blocking probes instead.

### The exclusive side: `hyperchat-maint-lock run` (requirement 1, 4)

```
hyperchat-maint-lock run --wait 600 --reason "library restart (web13 kit)" -- /path/to/kit.sh
# inside kit.sh, around its own pre-deploy backup:
hyperchat-maint-lock allow hyperchat-dev-pgbackup.service -- systemctl start hyperchat-dev-pgbackup.service
```

Waits up to `--wait` seconds (default 600) for running jobs to finish, then runs the command with both locks held and
returns its exit status. A lock that is not free in time → exit **70** and *nothing has changed*; the message names the
holder and every process that has the file open. The command keeps stdin (a kit may read its "GO" from the terminal)
and inherits the lock fds (the lock lives as long as the maintenance does) and `HYPERCHAT_MAINT_LOCK_PID` / `_START`.
SIGTERM and SIGHUP are forwarded to the command; SIGINT is forwarded as SIGTERM (a background child of a
non-interactive bash ignores SIGINT, so the kit must handle TERM; Ctrl-C therefore still stops it).

**Nested jobs (requirement 4).** A deploy kit holding the lock runs its own pre- and post-deploy backups with
`systemctl start hyperchat-dev-pgbackup.service`. Without help the wrapper inside that unit would wait for the lock the
kit holds, and the kit would wait for the unit: a deadlock that never
ends for a backup, which waits until the lock is free. `hyperchat-maint-lock allow UNIT... -- COMMAND`,
run inside the kit, writes `/run/hyperchat-maint/allow/UNIT` (the holder's pid and start time) **for exactly as long as
COMMAND runs**; the wrapper of that unit, finding a marker whose process is alive **and** the exclusive lock held, runs
inside the lock instead of waiting. The window is scoped on purpose: a marker that lasted the whole maintenance would
also let the 02:00 timer-fired backup run in the middle of a deploy. Two cases need no
extra care from the kit. The unit may **already be waiting** when the kit allows it (its 02:00 timer fired; systemd then joins
the kit's `systemctl start` to that run): the wrapper looks for the marker again at every poll (5 s). And the unit may be
**queued behind another waiting unit** it is ordered `After=` (off-site after pgbackup): while an allowed unit's start is
queued, `allow` also lets in every activating unit it is ordered after, and says so; that backup then runs while the kit
waits for its off-site start. Use a blocking `systemctl start` inside `allow`, not `--no-block`: a unit still running when
COMMAND returns is no longer protected by the kit's wait. The same bypass holds for a wrapper that is a child of the kit,
through the exported `HYPERCHAT_MAINT_LOCK_PID` or, when `env -i` or sudo dropped it, through the process tree. A marker of a
dead holder is ignored, the other two are still tried, and the next `run` clears it (a reused pid has another start time); `allow` refuses (71) outside a `run`.
Proven in `test_lock.sh` §8 and, through `systemctl start` under the real sandbox directives, in `live_systemd.sh` L3,
including a second start of the same unit outside its window, which waits. **Every maintenance script that starts a
wrapped unit must do so inside `allow`**; `systemctl start` without it blocks for the unit's whole wait: forever for a backup.

`hyperchat-maint-lock status` shows both locks (free, shared by jobs, exclusive), who has them open, the holder record
(and whether its process is alive), the allow markers and the last alert details. `status --quiet` exits 0 free,
1 held, 2 a lock file is missing; kits may use it as an advisory pre-check.

### The shared side: the drop-ins (requirements 2, 3)

Each drop-in resets `ExecStart=` and re-issues the unit's **own** command behind the wrapper:

```
ExecStart=
ExecStart=/usr/local/sbin/hyperchat-maint-jobwrap --unit %n --wait forever --alert-every 30m -- /opt/hyperchat/current/venv/bin/python -m app.backup.offsite upload --config /etc/hyperchat-backup/offsite-dev.env --latest
```

The wrapper takes the shared lock in slices of `--alert-every`; on every slice that passes without the lock it sends
an alert (`job DELAYED by maintenance`, with the holder's reason; `job OVERDUE` once 3 h have passed) and keeps
waiting. Jobs that must never be skipped (backups, off-site, `apt-daily-upgrade`) use `--wait forever`: they wait
**until the lock is free**, which is the moment the maintenance ends or its last process dies; that is the "retry until
done" of requirement 3, with an alert every 30 minutes meanwhile. The other jobs use a finite `--wait`; when it is
exhausted the wrapper sends `job NOT RUN, lock held for the whole wait` and exits **73** without having run anything,
the unit fails **loudly** (the wrapper's alert, plus the unit's `OnFailure=` where it has one: pgcheck says
`check FAILED ... status=73`) and the next scheduled run (`Persistent=` timers) covers it. No drop-in asks systemd to
restart a unit: systemd 255 (Ubuntu 24.04, DEV's version) refused `RestartForceExitStatus=` on the `Type=oneshot`
units ("isn't allowed for Type=oneshot services. Refusing.", CI run 49206425932), and `Restart=on-failure` would retry
real failures too. Exit 73 is distinct from `hyperchat-pgbackup`'s own 75 (an overlapping backup), whose `flock -n`
stays exactly as it was: it guards backup against backup, the interlock guards jobs against maintenance.

Once the lock is granted the wrapper `exec`s the job with the lock fd inherited: the shared lock is held for exactly as
long as any process of the job runs (for `apt-daily-upgrade`, `KillMode=process`, a dpkg child that outlives the main
process keeps maintenance out until it ends). `--job-timeout` re-applies a unit's own `TimeoutStartSec` to the job
itself, because the drop-in raises the unit's `TimeoutStartSec` by the wait; without that, a 30-minute wait would be
killed as "the job took too long". Units without a `TimeoutStartSec` of their own (the oneshot default) can wait until the lock is free.

| Unit | Lock | Wait | Alert | When the wait ends | Why |
|---|---|---|---|---|---|
| `hyperchat-dev-pgbackup`, `hyperchat-pgbackup` (inside the script, no drop-in) | root | until free | every 30 min (journal + alert unit without details: the sandbox cannot write the detail file) | runs | a backup is delayed, never skipped; a PostgreSQL restart mid-dump is the real conflict; while it waits the S0-6 monitor sees `hyperchat-pgbackup` in a process list and reports PENDING (then PENDING_PROLONGED), as for a running dump |
| `hyperchat-dev-offsite`, `hyperchat-offsite` | root | until free | every 30 min | runs | the pre-deploy set must be off-site before migrating; never copy a half-written set |
| `apt-daily-upgrade` (unattended-upgrades + needrestart's hook) | root | until free | every 30 min | runs | may upgrade libraries and restart daemons mid-operation; a security update is delayed, never silently skipped |
| `apt-daily` (download only) | root | 2 h | no | no (next run ≤ 12 h) | holds the apt list locks the restart kit checks |
| `hyperchat-dev-pgcheck` | root | 1 h (job 5 min) | at exhaustion | unit fails, its `OnFailure=` alert fires; next daily run | read-only, but reads needrestart/apt state a maintenance restart changes under it |
| `certbot` | root | 1 h | no | no (twice daily, 30-day margin) | its deploy hook reloads nginx: conflicts only with nginx changes |
| `hyperchat-cleanup`, `hyperchat-prod-cleanup` | jobs (user `hyperchat`) | 1 h (job 300 s) | journal only | unit fails (journal); next daily run | a PostgreSQL restart fails the run; waiting is cheap |
| `hyperchat-rates`, `hyperchat-prod-rates` | jobs (user `hyperchat-rates`) | 30 min (job 240 s) | journal only | no (hourly) | the next hourly run covers it; stale rates alert from the database (0065) |
| `hyperchat-dev-backup-monitor` | **none** | | | | read-only; already treats a running dump as PENDING; hash-pinned, not in this repository |
| `unattended-upgrades.service` (shutdown mode) | **none** | | | | only acts at shutdown; a maintenance reboot holds the lock, so no upgrade can be running then; `InstallOnShutdown` and `Automatic-Reboot` must stay false (the install check verifies) |
| poster, paymonitor, paymonitor-stripe, invscan, settlement-sync, worker | **pause-and-drain** | | | | continuous; a lock would not help (below) |

Both apt paths were read: `apt-daily.service` (`apt.systemd.daily update`: list refresh and download) and
`apt-daily-upgrade.service` (`apt.systemd.daily install`: unattended-upgrades, with needrestart's automatic restarts of
non-HyperChat daemons inside dpkg's post-invoke hook; `postgresql@*` is excluded by the PG-MAINTENANCE-POLICY file).
`unattended-upgrades.service` is the third path: `unattended-upgrade-shutdown --wait-for-signal` runs from boot and
acts only when the system shuts down (waits for a running upgrade; installs only with `InstallOnShutdown=true`, which
is off). The wrapper is not needed there because a maintenance reboot already holds the exclusive lock, so no
`apt-daily-upgrade` run can be in progress when shutdown begins. The `ExecStart` lines of the three system units
(`apt-daily`, `apt-daily-upgrade`, `certbot`) are Ubuntu's; `hyperchat-maint-install-check --repo` compares them with
the host's before anything is installed.

Service-user jobs cannot write the alert detail file or start a unit, so their alerts are journal lines only; they are
the jobs whose next scheduled run covers a delay anyway. Two drop-in lines fail a unit **before** the wrapper runs if
their prerequisite is missing, which is why the install order below creates them first: `SupplementaryGroups=hyperchat-maint`
needs the group (otherwise the unit fails with `216/GROUP`), and `ReadWritePaths=-/run/hyperchat-maint/alert` carries the
`-` so a missing directory is ignored rather than failing the unit (`226/NAMESPACE`); `hyperchat-maint-install-check`
checks both.

### The backup monitor's pins (DEV-MONITOR-PINS-20261214)

`/usr/local/sbin/hyperchat-dev-backup-monitor` (S0-6 v2, host-only, not in this repository) pins, for
`hyperchat-dev-pgbackup`: the sha256 and mode of the script, the unit and the timer; the drop-in directory's exact file
set (`cluster-17-hyperchat_dev.conf`, `retention.conf`, each hashed); the loaded unit's single `ExecStart` path,
`DropInPaths`, empty `User` and exact `Environment`; and the absence of any top-level `service.d`/`timer.d`. Any drop-in
on that unit, or a top-level drop-in, raises `RETENTION_DRIFT`/`CONFIG_CHANGED`. Therefore pgbackup takes its shared
lock **inside `hyperchat-pgbackup.sh`** (first thing after `set -euo pipefail`: when `/usr/local/sbin/hyperchat-maint-jobwrap`
is executable and `HYPERCHAT_MAINT_WRAPPED` is unset, it `exec`s the wrapper with itself as the command; test runs and
hosts without the wrapper run exactly as before). Installing the changed script changes `SCRIPT_SHA`: **the monitor's
`SCRIPT_SHA` pin is re-pinned in the same install step, between two monitor runs (04:15 / 16:15 UTC)**, as
docs/backup-recovery.md already requires for any script change. The monitor itself stays outside the lock: it is
read-only, treats a running dump as PENDING, and its F-1 sandbox cannot see `/run/lock` (`InaccessiblePaths`).

### Pause-and-drain: `hyperchat-maint-drain` (requirement 6)

The financial jobs run continuously (`OnBootSec`/`OnUnitActiveSec`), so no window and no lock can avoid them. They
are paused, drained and restored around a deploy, a PostgreSQL restart or any maintenance that must not meet them:

```
hyperchat-maint-drain pause  --name deploy-0097 --env dev --timeout 900 [--stop-worker]
# ... the maintenance ...; post-checks ...
hyperchat-maint-drain resume --name deploy-0097                      # ONLY after the post-checks pass
hyperchat-maint-drain alert  --name deploy-0097 --kind paused --text "deploy step 7 failed; timers stay paused"
hyperchat-maint-drain status --name deploy-0097
```

- `pause` records each timer's `is-enabled` and `is-active` state, **stops the timers** (no new run), then waits up to
  `--timeout` for every timer's `.service` to be inactive. A service still running is a financial pass in progress:
  it is **never** stopped, killed or signalled. When the wait runs out, the timers are started again exactly as
  recorded and `pause` exits 70: the maintenance is refused and nothing has changed.
- The worker (`hyperchat-worker`, `Type=exec`) is a separate, opt-in step (`--stop-worker`), taken only after the
  timers have drained, under the coordinator's conditions of 2026-12-14 (reading A): (1) a **database-idle gate**:
  the tool waits, bounded by `--worker-timeout` (default 55 s), until `pg_stat_activity` shows no open transaction for
  the worker's role (`--pg-port`/`--pg-db`, query run as `postgres` through `runuser`; `--worker-role`, default
  `hyperchat_app`, which the API shares, so API transactions count too; `--db-idle-cmd` replaces the query), and
  refuses (70) with the worker untouched on timeout; (2) **SIGTERM only**, as the worker's own graceful stop
  (`systemctl kill --kill-whom=main --signal=SIGTERM`): `app/worker.py:150-152` sets the stop event,
  `app/jobs/runner.py:166-178` stops claiming and lets running jobs finish for `shutdown_grace` = 50 s, **then cancels
  what is still running (`runner.py:172-174`)**. Because of that cancel the stop is not offered by default:
  `--stop-worker` is refused with that citation unless `--accept-shutdown-grace-cancel` is given (the gate makes a job
  in flight at the signal unlikely, not impossible: the worker claims every second); (3) **no SIGKILL by this tool and
  no stop job**: a `systemctl stop` would let systemd send SIGKILL at `TimeoutStopSec=60`, so the tool only signals, then
  waits `--worker-timeout` (default 55 s, polling every 0.5 s, faster than `RestartSec=3`) for the main process to exit,
  and only then runs `systemctl stop`, which cancels the pending `Restart=always` and signals nothing alive. A main
  process still alive at the bound is left exactly as it is: the timers are restored, the record is kept
  (`phase=worker-stopping`), an alert goes out. The unit's own `TimeoutStopSec` SIGKILL remains systemd's host-shutdown
  backstop (PostgreSQL rolls the transaction back), never this tool's path; proven in `live_systemd.sh` L7 with a
  worker that ignores SIGTERM (still alive after the tool gave up) and one that honours it (stopped, not restarted,
  started again by `resume`); (4) `resume`
  starts the worker again only if it was active before, and only when the operator runs it after the post-checks.
- The state file (`/var/lib/hyperchat-maint/drain-<name>.state`, 0600, atomic) is written **first** (`phase=pausing`,
  with the boot id) and completed last (`phase=paused`). An interrupted pause (SIGTERM, SIGINT, a dropped SSH session)
  restores the timers and removes the file on its way out; a pause killed outright leaves a complete record that
  `status` shows and `resume` restores. `resume` restores exactly what was recorded (starts what was active, leaves what
  was inactive, **never** touches enablement) and removes the file; after a reboot (stop is not disable, so enabled
  timers come back at boot) it says so and only reconciles, and `hyperchat-maint-boot-check.service` has already sent a
  `paused-lost` alert at boot for every such record. `pause` over a state file from a previous boot proceeds and
  replaces it; over one from this boot it refuses (already paused). A failed maintenance leaves the jobs paused and
  should call `alert --kind paused`; `status` exits 1 while paused.
- Default sets: `--env dev` = `hyperchat-ledger-poster`, `hyperchat-paymonitor`, `hyperchat-paymonitor-stripe`,
  `hyperchat-invscan`, `hyperchat-settlement-sync` (timers) and `hyperchat-worker`; `--env prod` = the
  `hyperchat-prod-*` names; `--timers a,b` for a custom list. A unit not installed is recorded as absent and skipped.

### Alerts

`hyperchat-maint-alert@<instance>.service` renders a Discord message from `/run/hyperchat-maint/alert/<instance>`
(a systemd credential) with `hyperchat-maint-notify`, through the same `notify.curl` credential as the off-site and
pgcheck alerts; the off-site and pgcheck notifiers are not touched. Kinds: `waiting` (job DELAYED by maintenance),
`exhausted` (job NOT RUN, lock held for the whole wait), `stopped` (job NOT RUN: stopped or rebooted while it
waited; its Persistent= timer has already counted the run, start the unit by hand), `notrun` (the same, reported by
`hyperchat-maint-boot-check` after the reboot), `boot-unverified` (the boot check could NOT verify from the journal whether
a job was skipped), `failed` (waiting for
the lock failed five times in a row, or the wrapper ended in any other way before the job started), `missing-lock`, `refused` (lock file unsafe), `paused` (financial jobs LEFT PAUSED), `paused-lost`
(paused financial jobs came BACK AT BOOT), `resumed`, `test`. `hyperchat-maint-notify --dry-run-all` prints every text
without sending.

A job whose sandbox cannot write the detail file (pgbackup) starts the instance `KIND:<unit>` instead, and the message is
worded from that name, so it never repeats the text of an older file. Stopping PostgreSQL under the lock also stops a backup
that is waiting (`Requires=`): that is alerted as `stopped`, and the backup must be started by hand after a plain stop and
start; `systemctl restart` of the cluster makes systemd start the backup again, and it goes back to waiting.

### A reboot during maintenance: skipped runs are found without logs

During a shutdown systemd refuses new start jobs and `/run` is wiped, so a `stopped` alert sent by a waiting job may
never arrive. `hyperchat-maint-boot-check.service` (once per boot) therefore reports every run the previous boot skipped
from three independent sources (owner requirement 2026-12-14):

1. **No log needed.** `hyperchat-maint-lock run` keeps `/var/lib/hyperchat-maint/holder.state` (boot id, since when,
   reason) while it holds the lock and removes it at the end, **except when the host is going down** (logind's
   `PreparingForShutdown` or systemd's `stopping`): an orderly reboot ends the run with SIGTERM, and the record must
   outlive it. Once "going down" was seen, no answer at all counts as going down too, until a clear "running" (for 30 minutes at most). The record is also kept when the
   state cannot be read: logind not answering is "unknown" even while systemd still says "running". If the previous
   boot left the record, the boot check reads each forever-job timer's `LastTriggerUSec`
   (systemd's own `Persistent=` stamp): a trigger after the maintenance took the lock and before this boot started is a run
   that waited and never happened, alerted as `notrun`, unless the record says the unit succeeded inside an `allow` window
   (`ran=`). A timer whose last trigger cannot be read is alerted as could-not-determine. This covers
   `hyperchat-dev-pgbackup`, whose sandbox cannot write outside the backup directory. With back-to-back maintenance the
   record also lists the jobs that were already waiting, or queued behind a waiting one, when it began (`waiting=`): they are reported although their trigger
   is older.
2. `/var/lib/hyperchat-maint/notrun/<unit>` records the wrapper writes when it is stopped while waiting or the wait itself
   fails, removed when the unit next runs (off-site and
   pgcheck have the directory in `ReadWritePaths`).
3. The previous boot's journal, asked per unit (`journalctl -b -1 _SYSTEMD_UNIT=<unit>`, "ALERT (stopped)" lines), so a line
   logged by another unit counts for nothing. When that journal is unavailable
   (volatile, rotated, vacuumed, or the command fails or returns nothing) the check **fails closed**: a `boot-unverified`
   alert says the journal could not verify whether a job was skipped and states what source 1 found.

Each finding becomes a record under `/var/lib/hyperchat-maint/notrun` first, and the record is removed only when its alert was
**sent** (the check waits for the alert unit's result, after `network-online.target`, up to five attempts a minute apart). While
one is undelivered the boot-check service is failed, `hyperchat-maint-lock status` lists it, and the next boot check
(`systemctl start hyperchat-maint-boot-check.service`, or the next boot) tries again.

A maintenance reboot is `hyperchat-maint-lock run --reason reboot -- systemctl reboot`. `systemctl reboot` returns as soon as
the reboot is queued, so `run` then **keeps the lock until the host goes down**, and a waiting job that is granted the lock
during a shutdown does not start: no dump begins only to be killed. (`shutdown -r +10` merely schedules a reboot and is not
covered; use an immediate one.) The shutdown signals are simulated in the tests; a real reboot under the lock is install step 7.

Independently of all of this, the S0-6 backup monitor judges backups from the backup directory itself: the 02:00
window with no successful run and no set is `MISSED_WINDOW` (CRITICAL), and the newest verified set's age raises
`FRESHNESS_WARNING` over 26 h and `FRESHNESS_CRITICAL` over 50 h; a failing `journalctl` makes the monitor run fail (exit
70, `MONITOR_FAILED` through its `OnFailure=`). `backend/tests/maint/test_monitor_freshness.py` runs the installed
monitor's own `evaluate()` (a byte-identical, sha-pinned copy, `s06-v2-oracle2`) on "backup skipped by a reboot during
maintenance, journal gone" and asserts those codes; its docstring lists what is and is not covered (the unit wiring and
delivery are not; off-site copy age is not a monitor rule).

### Exit statuses

| Status | Who | Meaning |
|---|---|---|
| 70 | `hyperchat-maint-lock run`, `hyperchat-maint-drain pause` | busy: the lock was not free, or a financial pass did not finish, within the wait; **nothing changed** |
| 71 | lock, drain | refused: unsafe lock file, not root, already paused, nothing paused |
| 73 | `hyperchat-maint-jobwrap` | a finite lock wait exhausted (or an unsafe lock file): the job did not run; the unit fails loudly, the next scheduled run covers it |
| 64 | all | usage |
| other | lock | the maintenance command's own exit status |

## Installation (DEV first; every step needs an owner go; nothing here has been run)

Run on the host as root, from a checkout at the merged commit. The windows stay; the kits are not changed by these steps.

1. Pre-check: `bash deploy/maint/hyperchat-maint-install-check --repo /path/to/checkout` must print no `FAIL`
   (it compares every shipped drop-in with the host unit's own `ExecStart`; a mismatch means the host unit differs
   from the repository's and the drop-in must not be installed as is). Also confirm
   `apt-config dump | grep -E 'InstallOnShutdown|Automatic-Reboot'` shows both off (the check does this too).
2. Group and users: `groupadd --system hyperchat-maint`. The drop-ins add the group to `hyperchat` and `hyperchat-rates`
   as a supplementary group at run time; no `/etc/group` membership is needed, and the install check asks only for the group
   and for the unit's effective `SupplementaryGroups=`.
3. Files: `install -d -m 0755 /usr/local/lib/hyperchat-maint && install -m 0644 deploy/maint/hyperchat-maint-common.sh
   /usr/local/lib/hyperchat-maint/`; `install -m 0755 deploy/maint/hyperchat-maint-{lock,jobwrap,drain,notify,install-check}
   /usr/local/sbin/`; `install -m 0644 deploy/maint/tmpfiles.d/hyperchat-maint.conf /etc/tmpfiles.d/`;
   `systemd-tmpfiles --create /etc/tmpfiles.d/hyperchat-maint.conf`; `install -m 0644
   deploy/maint/hyperchat-maint-alert@.service deploy/maint/hyperchat-maint-boot-check.service /etc/systemd/system/`;
   `systemctl daemon-reload && systemctl enable hyperchat-maint-boot-check.service`.
4. Smoke, before any drop-in: `hyperchat-maint-lock status` (both free), `hyperchat-maint-lock run --reason smoke -- true`
   (exit 0), `hyperchat-maint-notify --dry-run-all`, and one real alert: write a detail file and start the unit
   (`printf 'kind=test\ninstance=TEST\nhost=%s\nat=%s\ntext=installation test\n' "$(hostname)" "$(date -u +%FT%TZ)"
   >/run/hyperchat-maint/alert/TEST; systemctl start hyperchat-maint-alert@TEST.service`) and see it in Discord.
5. Drop-ins, one job at a time, between that job's runs, each followed by `systemctl daemon-reload`,
   `systemd-analyze verify <unit>` and `systemctl cat <unit>` (the wrapped command must equal the unit's own):
   `install -d /etc/systemd/system/<unit>.d && install -m 0644 deploy/maint/dropins/<unit>.d/50-hyperchat-maint.conf
   /etc/systemd/system/<unit>.d/`. Order on DEV: `hyperchat-rates` (hourly, cheapest to watch), `hyperchat-cleanup`,
   `hyperchat-dev-pgcheck`, `hyperchat-dev-offsite`, `apt-daily`, `apt-daily-upgrade`,
   `certbot`. The DEV host's own timer overrides (off-site at ~05:34, rates at :59) are timer drop-ins and are not
   touched: the service drop-ins here do not change *when* a job runs, only that it waits for a held lock.
6. `hyperchat-dev-pgbackup` gets **no drop-in** (the S0-6 monitor pins its drop-in set): install the changed
   `deploy/backup/hyperchat-pgbackup.sh` as `/usr/local/sbin/hyperchat-pgbackup` (0750) and re-pin the monitor's
   `SCRIPT_SHA` in the same step, between two monitor runs: the installed `/usr/local/sbin/hyperchat-dev-backup-monitor`
   pins the **old** script's hash and raises `CONFIG_CHANGED` until it is changed (the test fixture copy of the monitor under
   `backend/tests/maint/fixtures/` then no longer equals the installed one and is refreshed with it); `systemctl cat hyperchat-dev-pgbackup.service` must still show
   exactly the two pinned drop-ins. Then the post-check: `hyperchat-maint-install-check` (no `--repo`) must print
   `RESULT PASS`.
7. Overlap test on DEV (the §7 step 1 of the analysis, in a normal window): hold the lock
   (`hyperchat-maint-lock run --reason "overlap test" -- sleep 900`) and `systemctl start --no-block hyperchat-rates.service`
   in another shell: the unit stays `activating`, `journalctl -u hyperchat-rates` shows the wait, the job runs right
   after the holder exits. Then the same with `hyperchat-dev-pgbackup.service` and a short holder: the backup runs,
   verifies and the monitor stays green. Then `hyperchat-maint-lock run --wait 60 --reason "refusal test" -- true`
   while a job holds the shared lock: exit 70. Then an overlap of the backup longer than 30 minutes to see an
   alert arrive, a kit that allows a backup that is already waiting, and one real
   `hyperchat-maint-lock run --reason reboot -- systemctl reboot` while a backup waits: after the boot, a `notrun` alert
   names the backup and `hyperchat-maint-boot-check.service` has succeeded. Also prove on the host that the off-site unit's
   own sandbox can start the alert unit: let it wait past one alert interval, or stop it while it waits, and see the alert.
8. Only after 7 and a separate owner approval: the restart kit's and the deploy kit's fixed-window check becomes
   `hyperchat-maint-lock run --wait 600 ...` with the active-job checks kept as a second line, the production deploy
   kit gains `hyperchat-maint-drain pause`/`resume` around the migration, and the guard windows are retired.

## Verification (any time, read-only)

- `hyperchat-maint-install-check` → `RESULT PASS`.
- `hyperchat-maint-lock status` → both locks free (or who holds them), no stale holder record.
- `systemctl cat hyperchat-dev-offsite.service` → the drop-in's wrapped command equals the unit's own `ExecStart`;
  `systemctl cat hyperchat-dev-pgbackup.service` → exactly the two pinned drop-ins, no interlock drop-in.
- `stat -c '%U:%G %a' /run/lock/hyperchat-maint.lock /run/lock/hyperchat-maint-jobs.lock` → `root:root 600`,
  `root:hyperchat-maint 640`; `stat -f -c %T /run/lock` → `tmpfs`.
- `journalctl -u <job>` after a run → `hyperchat-maint-jobwrap: <unit>: starting job` with no wait, or the wait line.
- After a reboot: the files exist again (tmpfiles), `hyperchat-maint-drain status --name <x>` shows nothing paused.

## Rollback

Removing the drop-ins returns every unit **except pgbackup** to exactly what it was: pgbackup has no drop-in, its script
re-runs itself through the wrapper. The helper, the alert unit and the lock files are inert without them.

1. `rm /etc/systemd/system/<unit>.d/50-hyperchat-maint.conf` for every wrapped unit (keep other drop-ins in those
   directories, e.g. the DEV cluster and timer drop-ins), then `systemctl daemon-reload` and
   `systemctl cat <unit>` to confirm the original `ExecStart`.
2. pgbackup: put the previous script back as `/usr/local/sbin/hyperchat-pgbackup` (0750) and set the monitor's `SCRIPT_SHA`
   back to its hash in the same step, between two monitor runs. (Without `/usr/local/sbin/hyperchat-maint-jobwrap` the new
   script also runs unwrapped, exactly as before, and its pin stays valid: step 3 alone therefore unwraps it too.)
3. Optional, to remove everything: `systemctl disable --now hyperchat-maint-boot-check.service`;
   `rm /etc/systemd/system/hyperchat-maint-alert@.service /etc/systemd/system/hyperchat-maint-boot-check.service /etc/tmpfiles.d/hyperchat-maint.conf
   /usr/local/sbin/hyperchat-maint-{lock,jobwrap,drain,notify,install-check}`, `rm -r /usr/local/lib/hyperchat-maint
   /run/hyperchat-maint /var/lib/hyperchat-maint`, `rm /run/lock/hyperchat-maint.lock /run/lock/hyperchat-maint-jobs.lock`,
   `groupdel hyperchat-maint`, `systemctl daemon-reload`.
4. A maintenance in progress is not affected by a rollback: the kernel lock lives in the holder's open fd until it exits.

## Known limits

- Linux flock has no writer priority: a continuous stream of shared holders could starve an exclusive waiter. The jobs
  run for seconds and are spread over the day; `--wait` bounds the exposure (refusal after 10 min by default).
- A compromised service user in `hyperchat-maint` can hold the jobs lock and delay maintenance (never a root job);
  `hyperchat-maint-lock status` names the process.
- A maintenance script that starts a wrapped unit outside `hyperchat-maint-lock allow` blocks for that unit's wait:
  forever for a must-not-skip job (see Nested jobs).
- There is no systemd-level retry (systemd 255 refused `RestartForceExitStatus=` on the oneshot units): the must-not-skip
  jobs wait until the lock is free instead; a finite-wait job that outlasts its wait costs that run, loudly.
- A backup waiting for the lock shows up as PENDING to the S0-6 monitor (its `pgrep -f hyperchat-pgbackup` matches the
  waiting wrapper's command line), exactly as a running dump does; PENDING_PROLONGED follows at the next check.
- The three system-unit drop-ins (`apt-daily`, `apt-daily-upgrade`, `certbot`) wrap the `ExecStart` lines read from the
  DEV host on 2026-12-14 (DEV-SYSTEMD-FACTS-20261214; certbot's carries `--no-random-sleep-on-renew`); the install
  pre-check compares them again before anything is installed. Production's units may differ.
- DEV facts read on 2026-12-14 (DEV-SYSTEMD-FACTS-20261214): `hyperchat-dev-offsite` has `alert.conf`
  (`OnFailure=hyperchat-offsite-alert@%n`, `OnSuccess=hyperchat-offsite-ok@%n`) and a timer drop-in (05:30 + 10 min);
  `hyperchat-dev-pgbackup` has `cluster-17-hyperchat_dev.conf` and `retention.conf` (pinned); rates, cleanup, pgcheck,
  apt and certbot have no drop-ins; `/run/lock` is tmpfs 1777 (5 MiB, noexec). The financial timers other than
  `hyperchat-paymonitor` (disabled) are not installed on DEV yet; the drain tool records them as absent.
