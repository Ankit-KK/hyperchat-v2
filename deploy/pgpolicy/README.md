# DEV PostgreSQL maintenance policy files

Files for the controlled PostgreSQL maintenance policy of the Oracle DEV host (owner decisions 2026-12-09). The policy
text, the install procedure (step scripts with a verify each) and the rollback live in the coordination folder
(`PG-MAINTENANCE-POLICY-20261209.md`); nothing here is installed by merging this change.

| File | Installed as | Purpose |
|---|---|---|
| `hyperchat-pg-update-check` | `/usr/local/sbin/hyperchat-pg-update-check` (0755) | daily, read-only: pending PostgreSQL updates and restarts, first-seen ages, exit 0/3/4/5 (2 = cannot check) |
| `hyperchat-dev-pgcheck.service` | `/etc/systemd/system/` | runs the check, sandboxed, no network; `OnFailure=hyperchat-dev-pgcheck-alert.service` |
| `hyperchat-dev-pgcheck-alert.service` | `/etc/systemd/system/` | sends the Discord alert (the same credential as the off-site alert, which is untouched) through `hyperchat-pgcheck-notify` |
| `hyperchat-pgcheck-notify` | `/usr/local/sbin/hyperchat-pgcheck-notify` (0755) | words the alert from the exit status: 3/4 "[DEV] PostgreSQL maintenance required" with the pending items, 5 "[DEV] PostgreSQL maintenance OVERDUE", anything else "[DEV] PostgreSQL maintenance check FAILED (unexpected)"; `--dry-run` and `--dry-run-all` print the messages without sending |
| `hyperchat-dev-pgcheck.timer` | `/etc/systemd/system/` | daily 07:30 UTC, after the 06:2x-06:4x `apt-daily-upgrade` run |
| `53hyperchat-pg-hold` | `/etc/apt/apt.conf.d/` | unattended-upgrades `Package-Blacklist`: `postgresql-.*`, `libpq5`, `libpq-dev` |
| `hyperchat-pg-pin` | `/etc/apt/preferences.d/` | libpq5 stays on 18.*, postgresql-common on 257* (a new major is never pulled in by accident) |
| `hyperchat-postgresql.needrestart.conf` | `/etc/needrestart/conf.d/hyperchat-postgresql.conf` | needrestart never restarts `postgresql@*`; it still lists it as outdated |

Limits the check enforces: 7 days for an update within the installed major and for a pending restart of `postgresql@*` or a
`hyperchat-*` unit, 2 days when the operator creates `/var/lib/hyperchat-pgcheck/critical`, 30 days for the packaging set
(postgresql-common, PG15 packages). A new major (libpq5 19, postgresql-common from PGDG) is logged only, never alerts,
and is installed only after its own owner decision. The check never installs, upgrades or restarts anything; the
`apt-mark hold` on the PostgreSQL packages is applied by the install procedure, not by this directory.

Tests: `backend/tests/pgpolicy/test_pg_update_check.py`.
