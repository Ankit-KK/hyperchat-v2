# Release and rollback of migration 0118 (creator sign-in data, Q-16)

The code (#413, #433) and migration 0118 are **one release**. Nothing here is approved to run: the window, the release
and a rollback each need the owner's go.

> **Never mix them.** No older release runs against 0118, and the release with 0118 never runs without it. **The
> software does not refuse either mix by itself:** both would start. With an older release every signed-in request
> would fail (its user read on each request names columns that `hyperchat_app` can no longer read), and the new one
> could not change a creator's owner or purge expired links. So the services stay disabled until
> `deploy/tools/check-release-head.sh` says `OK`.

`<new>` is the release with 0118. `<back>` is the release to go back to: its newest migration must be **0117**. The
units below are DEV's; production's are `hyperchat-prod-...`. `deploy/` and `docs/` are not part of a server release:
run the checks and the SQL files from a root-owned copy of `<new>`'s commit.

## Before the window
1. `<back>` is installed, runs, and `check-release-head.sh <dev|prod> <back>` says `OK`. If the database is below 0117,
   deploy `<back>` first, with its own gates. Without a working `<back>` there is no rollback: do not start.
2. `<new>` is installed next to it, and `release-trees.sh copy` has run for both (`deploy/README.md`, steps 1-3).
3. A fresh backup exists and is verified (`docs/backup-recovery.md`).
4. No legacy password import is running.

## Release
1. **Stop everything that runs a release, and keep it from starting again,** also if the server restarts. First write
   down which units are enabled:

   ```
   for u in hyperchat-{api.socket,api.service,worker.service,cleanup.timer,alert-delivery.service} \
            hyperchat-{paymonitor,paymonitor-stripe,rates,invscan,ledger-poster,settlement-sync}.timer; do
     systemctl is-enabled --quiet "$u" 2>/dev/null && echo "$u"
   done > /root/0118-units
   xargs -r systemctl disable --now < /root/0118-units
   systemctl stop hyperchat-{api,cleanup,paymonitor,paymonitor-stripe,rates,invscan,ledger-poster,settlement-sync}.service
   ```
   The step-up verifier has its own release and may keep running: 0118 changes none of its rights.
2. **Check that nothing is connected:** this must return no row.

   ```
   SELECT usename, count(*) FROM pg_stat_activity
   WHERE usename IN ('hyperchat_app', 'hyperchat_auth', 'hyperchat_lifecycle', 'hyperchat_worker') GROUP BY 1;
   ```
3. **Remember the administrators:** open `psql` as `hyperchat_migrator`, run `\i admins_before.sql`, and leave that
   session open.
4. **Migrate** with `<new>`: `alembic upgrade 0118` (full command: `deploy/README.md`, step 4). It is one transaction.
   - **It fails:** nothing changed and the head is still 0117. Enable the units again; they still run `<back>`.
   - **It succeeds: from this moment only the rollback below leads back.** `<back>` must not start before it is done.
5. **Switch** the release: `release-trees.sh switch <dev|prod> <new>`.
6. **Check before anything starts.** If one of these fails, start nothing: repair it, or do the rollback.
   - `\i admins_compare.sql` in the open session: `differences` is 0 and `administrators` is the expected number.
   - `check-release-head.sh <dev|prod> <new>` says `OK`.
   - The `post` checks of `deploy/README.md`, step 4, that apply before a start.
7. **Start:** `xargs -r systemctl enable --now < /root/0118-units`, then the checks that need running services. Sign in
   as an administrator and as a creator, and request a password reset.

## Rollback
For whenever 0118 is applied and `<back>` must run, whether or not users came back already. Restoring the backup is only
for a damaged database: it would lose everything written since.

1. Stop and disable the units and check that nothing is connected (Release, steps 1 and 2). Keep the first
   `/root/0118-units`.
2. **Only if a password import ran on 0118 and must be undone:** run `rollback_import.sql` now, as `hyperchat_auth`
   (`docs/operations/d1-auth-freeze/README.md`). After the downgrade that role can no longer read the import ledger.
3. Run `\i admins_before.sql` in a new session and leave it open.
4. **Downgrade with `<new>`** (`<back>` does not know 0118): `alembic downgrade 0117`. It is one transaction.
   - **It fails:** nothing changed, the head is still 0118, and only `<new>` may run.
5. `release-trees.sh switch <dev|prod> <back>`.
6. Before anything starts: `admins_compare.sql` shows 0 `differences`, and `check-release-head.sh <dev|prod> <back>`
   says `OK`.
7. Enable and start the units.

**The rights afterwards are exactly those of 0117:**

| | `hyperchat_app` | `hyperchat_worker` | `hyperchat_readonly` | `hyperchat_auth` |
|---|---|---|---|---|
| The six sign-in tables | read and write, whole tables | read and write, whole tables | read, whole tables | not changed by 0118 |
| `d1_hash_import_ledger` | read, insert | nothing | read | nothing |
| Rights 0118 gave for the moved operations | | | | gone |
| A creator's owner | can change it | as before 0118 | cannot | as before 0118 |

0024's guards still protect administrators. But the general roles can read creators' password hashes again: **Q-16 is
open again,** so do not stay in this state longer than needed.

**What happens to data written while 0118 was live.** Neither direction changes a row:

| | After the rollback |
|---|---|
| Sessions | valid until their normal end; nobody is signed out |
| Password-reset and email links | open ones work until they expire; purged ones had expired already |
| Invitations | open ones can still be accepted, also those issued on 0118 |
| Changed creator owners | stay changed |
| Imported password hashes and their ledger | stay, unless step 2 undid them |

## Tests
CI runs these on PostgreSQL 17:
- `test_0118_release_and_rollback_leave_every_administrator_identical`, with the two SQL files here and
  `rollback_import.sql` exactly as written;
- `backend/tests/auth/test_hash_import_login.py`: a promotion at the same moment as the import or its rollback;
- `backend/tests/test_deploy_release_head.py`: the pre-start check.
