# Backup and disaster recovery

Repository-side backup, verification and recovery for HyperChat V2 (A3).

**Status:**
- **DEV:** the backup and the off-site copy run nightly. The DEV off-site copy has been live since 2026-11-23: a
  Cloudflare R2 bucket in a separate backup-only account, object lock, and an offline GPG key.
- **Production:** the nightly backup still runs the pre-manifest script, and there is no off-site copy yet. The
  production off-site plan (backup item F-1) uses the standalone tools tree below; each step needs approval.
- **Approvals:** every server step is marked **[APPROVAL]**.

## What exists

| Piece | What it does | Where |
|---|---|---|
| Local backup | One verified **set** per run and environment | `deploy/backup/hyperchat-pgbackup.sh` (installed as `/usr/local/sbin/hyperchat-pgbackup`) |
| Production schedule | Production backup, 02:30 UTC (unchanged) | `hyperchat-pgbackup.{service,timer}` |
| DEV schedule | DEV backup, 02:00 UTC (new) | `hyperchat-dev-pgbackup.{service,timer}` |
| Set loader | Manifest, names and SHA-256 of every file; no symlinks; environment checks | `app.backup.sets` |
| Restore verification | Restores into a disposable PostgreSQL and checks schema and security invariants | `python -m app.backup.restore_check` |
| Witness selection | Chooses the KYC witness to keep after a recovery; read-only | `python -m app.backup.witness select` |
| Off-site copy | Optional; encrypted, verified, never overwrites or deletes | `python -m app.backup.offsite`, `hyperchat[-dev]-offsite.{service,timer}`, `offsite.env.example` |
| Production backup tools | `app/backup/{sets,offsite}.py` of a merged commit and a venv with the boto3 closure, for production's off-site unit only | `/opt/hyperchat-backup-tools/releases/<commit>`, `current` link ([below](#production-tools-tree)) |

### Environments
PostgreSQL 17 is the only application version. PostgreSQL 15 is used only to restore retained historical sets (every set taken
before 2026-12-07 is a PostgreSQL 15 dump, and `restore_check` refuses any `pg_restore` of another major): CI keeps that path
tested (`backend/tests/backup/test_pg15_historical_restore.py` restores a real PG15-format set with the PG15 tools and shows the
17 tools refuse it; the job fails, never skips, when the PG15 tools are missing). That test builds its PG15 set at the
retained sets' revision (0077), because migration 0114 needs PostgreSQL 16 or later.

| | Production | DEV |
|---|---|---|
| Database | `hyperchat` | `hyperchat_dev` |
| Cluster | `17/hyperchat`, port 5432 | `17/hyperchat_dev`, port 5433 (DEV's own host, PostgreSQL 17, since 2026-12-07); before that `15/restoretest`, port 5433, on the shared VPS |
| Tools | `/usr/lib/postgresql/17/bin` | `/usr/lib/postgresql/17/bin`; `/usr/lib/postgresql/15/bin` **only** to check and restore the retained historical sets taken on `15/restoretest` |
| Local directory | `/var/backups/hyperchat` (root 0700) | `/var/backups/hyperchat-dev` (root 0700) |
| KYC witness | `/var/lib/hyperchat-kyc/prod.witness` | `/var/lib/hyperchat-kyc/dev.witness` |
| Off-site prefix | `prod/` | `dev/` |

**Fixed per environment:**
- The script refuses any setting that crosses environments: database, port, cluster, directory or witness.
- `test` is a third profile for disposable `hc_backuptest_*` databases only. It never touches `/var/backups` or a real witness.

**Not backed up here:** `hyperchat_restore_test`, the read-only legacy source on the DEV cluster. It can be re-created from the legacy dump.

## A backup set
Each run writes one set (`<db>_<UTC>`), all or nothing:

| File | Content |
|---|---|
| `.dump` | `pg_dump -Fc`, made with the **source cluster's own major version**. The script checks the tools and the answering server against the named cluster. It waits at most 120 s for each table lock (`--lock-wait-timeout`, T27): a migration holding a table fails that night's backup visibly instead of hanging it, and leaves no set. |
| `.dump.sha256` | `sha256sum -c` format, as before |
| `.witness` | A copy of the environment's KYC witness, taken **after** the dump. **Absent** when the witness file does not exist and the database has no KYC history (no enforcement table, or draft at generation 0). The manifest then records `witness_status: "not_applicable"`. That is the API's own untouched state, where `app.kyc.witness` writes nothing yet, as in production before its first enforcement change |
| `.manifest.json` | Written **last**: environment, database, cluster, server version, Alembic head, KYC and MFA enforcement state before the dump, every file's SHA-256, archive TOC count. No secrets. A schema without an enforcement table (production at 0009, DEV at 0019) records it as `""` (KYC generation `0`). An enforcement table that exists but doesn't hold exactly one row, or any failed query, fails the backup: it is never recorded as absent. |

- **Atomicity:**
  - Everything is built in a private `.partial-*` directory.
  - The archive is checked with `pg_restore -l` and fsynced.
  - Files are then renamed into place, with the manifest last.
  - A failed run leaves no set. A set without a manifest is **incomplete** and is never used.
- **Overlap:** `flock` refuses a second run on the same directory (exit 75).
- **Permissions:** the directory and files are root-only (umask 077). A directory that is group/other-accessible or a symlink is refused.
- **Retention (fail-closed):**
  - Before pruning, every set of **this** database is **verified**: regular files only (no symlinks), the manifest is
    readable and names this database and set, the dump matches the manifest's SHA-256 and its `.dump.sha256` file, the
    witness matches when the manifest names one, and a witness is present whenever the set has KYC history (state
    other than draft, or generation above 0).
  - Only verified sets count toward the newest 3 (`KEEP_MIN`). A verified set older than 14 days is removed only while
    more than 3 newer verified sets exist, so broken newer sets can never push out the last recoverable one.
  - A set that fails verification is **never removed automatically**: it is reported, and the unit exits 4.
  - If verification itself cannot run, nothing counts as verified and nothing is pruned.
  - A set is removed manifest first. Leftovers of an interrupted removal (files without a manifest) and old-layout dumps
    are removed only once 3 verified sets exist.
  - Never follows a symlink and never touches other files or another database's sets.
- **Exit codes:**

  | Code | Meaning |
  |---|---|
  | 0 | ok |
  | 2 | refused configuration |
  | 1 | backup failed |
  | 3 | set written, but the witness is missing while the database has KYC history, or the witness path exists but is not a readable plain file (the unit fails visibly) |
  | 4 | set written, but an older set failed verification; it is kept for the operator (never pruned) |
  | 75 | another run is in progress |

- **Logs:** names, sizes, counts and hashes only.

## Verifying a set (backup validity vs recoverability)
```
sudo PYTHONDONTWRITEBYTECODE=1 ../venv/bin/python -m app.backup.restore_check --env prod --dir /var/backups/hyperchat \
     --set hyperchat_<UTC> --pg-bin /usr/lib/postgresql/17/bin --scratch --scratch-user postgres \
     --roles-sql /root/hyperchat-roles-<commit>/roles.sql --output /root/restorecheck.json
```
(from `/opt/hyperchat-prod/current/backend`; on DEV: `--env dev --dir /var/backups/hyperchat-dev --set hyperchat_dev_<UTC> --pg-bin /usr/lib/postgresql/<major>/bin`,
where `<major>` is the **set's** source major: a set taken on `15/restoretest` is verified with the 15 tools, also after
DEV moved to PostgreSQL 17, so a DEV host keeps the 15 binaries while any 15 set is in retention)

**`--roles-sql` is required on the servers.**
- `--scratch` first creates the HyperChat roles in the empty scratch cluster from `deploy/postgres/roles.sql`.
- The tool's default is that file inside the release, but a release holds only `backend/` and `database/` (deploy/README.md), so the default path does not exist there.
- Pass a root-only copy of the **deployed commit's** `roles.sql`, staged and checked from the workstation:
  ```
  git show <commit>:deploy/postgres/roles.sql | ssh root@VPS "install -d -o root -g root -m 0700 /root/hyperchat-roles-<commit> && umask 077 && cat > /root/hyperchat-roles-<commit>/roles.sql"
  git show <commit>:deploy/postgres/roles.sql | sha256sum                  # workstation
  ssh root@VPS "sha256sum /root/hyperchat-roles-<commit>/roles.sql"       # must print the same hash
  ```
- The file only creates roles inside the scratch cluster, which is deleted afterwards; it never touches a live cluster.
- `--server … --disposable-server` does not read it: that server's roles must already exist.

**Where it restores:**
- `--scratch` creates a private cluster in a temporary directory: a Unix socket there, no TCP. It is stopped and deleted afterwards.
- `--server … --disposable-server` restores into a new database `hc_restorecheck_*` on a server the caller declares disposable, and drops it afterwards.
- The live socket directory and the live database names are refused.

**What it reports (three separate answers, never one "ok"):**
- **`structurally_valid`** = `backup_valid` and `restore_valid`:
- **`backup_valid`:** the manifest, the SHA-256 of every file, a readable archive whose TOC matches the manifest, and restore tools of the source's major version.
- **`restore_valid`:**
  - a complete single-transaction restore into the **same major version**;
  - the Alembic head equals both the manifest and this checkout's newest migration;
  - every object is owned by `hyperchat_owner`, except `admin_closed_history()` (from 0114 on: exactly `hyperchat_history`).
    Its column rights and its one membership are not checked here: run the payment verifier after a restore too;
  - no privileges for `PUBLIC`;
  - every guard trigger (`aaa_`/`aab_`/`aac_`) is enabled;
  - every runtime role (every role of `roles.sql` but the owner and the migrator) exists, and none holds a privilege beyond
    `backend/app/backup/protected_objects.json` (T26): per function (EXECUTE) and per table and privilege, the roles
    allowed and the revision from which that holds, so an older set's wider grant is not a leak. The file is
    generated from a clean step-by-step migration (`tests/backup/protected_objects_gen.py`) and a database test
    requires it to match;
  - every public function and table is known to that file, and the set is not newer than it (`unknown_objects`,
    `protected_objects_cover_the_set`): an object added by a later migration is never passed unchecked. **Every
    migration PR** sets `PROTECTED_THROUGH` in `restore_check.py` to its revision and regenerates the file
    (`python -m tests.backup.protected_objects_gen "<dsn of a throwaway server with roles.sql>"`); a unit test fails
    until it does;
  - the enforcement rows are sane;
  - the KYC generation is not behind the manifest.
- **`kyc_witness`:** how the restored database compares with the newest witness given, exactly as the API would judge
  it (details in `witness`):
  - `consistent`, or `not_applicable` (no witness, and the database has no KYC history: draft, generation 0);
  - `inconsistent` (`restore_suspected`): the **expected** answer for an older backup. New donations stay blocked;
  - `missing`: the database has KYC history but no usable witness was given.
- **`live_operation_approved`:** always `false`. The tool never approves resuming live operation, never acknowledges
  a restore and never installs or replaces a witness. `live_operation_blockers` lists what remains, e.g.
  `kyc_witness_inconsistent`, `sessions_revoke_required`, `obs_links_revoke_required`, `authority_reapply_required`, `stepup_state_unconfirmed`
  (or `stepup_enforcement_behind`), `transcription_restart_required`, `external_reconciliation_required`, `owner_approval_required`.

**Exit codes:** 0 structurally valid with the witness consistent / not applicable; 3 structurally valid but the
witness inconsistent, missing or not checked; 1 not structurally valid, or the check failed.

**No answer means the application is recoverable.** Also needed:
- the environment's credentials (`api.env`, the verifier, the operator's Google client);
- the R2 media objects;
- Razorpay, Didit, Pusher and bot state;
- the newest KYC witness.

**Version rule:** restore into the source's major version. A production (17) set is verified with 17 tools; a DEV (15) set with 15 tools. Dumps of 17 can contain settings that 15 rejects.

## KYC restore witness (docs/kyc-rollout.md)
The witness is what stops an older database from silently undoing:
- later restrictions;
- revoked grace;
- an activated or closed enforcement;
- once its history has started (migration 0045): creator suspensions and Didit account revocations.

It protects only while it is **not** restored together with an older backup: an old database plus its own old witness looks consistent.

**What the tooling guarantees:**
- **Capture:** each set carries a copy of the witness, taken **after** the dump, so it is at least as new as the database in that set. It gives disaster recovery a witness when the server itself is lost.
- **Selection:** after a recovery, keep the **newest copy that exists anywhere**: the live file, every local set, every off-site set.
  - `python -m app.backup.witness select <every copy>` requires all copies to be one append-only history (each a byte prefix of the newest), and picks the newest.
  - It refuses diverged copies: tampering, a re-initialised file, or another environment's file. It writes nothing.
- **Never automatic:** installing the chosen file (append-only, `chattr +a`) and acknowledging the restore stay manual operator steps:
  1. Compare the audit with the witness.
  2. Re-apply the lost revocations and restrictions.
  3. Run `python -m app.kyc.operator acknowledge-restore`.

  No tool here re-anchors anything.
- **Isolation:** DEV and production witnesses are separate files, separate copies and separate prefixes. A set of the other environment is refused.

**When the database and witness generations differ:**

| Database vs newest witness | Meaning | Action |
|---|---|---|
| Same generation and chain | Consistent | None. Donations allowed. |
| Database behind, or another chain at the anchor | Changes after the backup are lost | New donations stay blocked (`restore_suspected`). Follow the after-restore steps in `docs/kyc-rollout.md`. **[APPROVAL]** for `acknowledge-restore`. |
| Witness missing while the database has history | Protection lost | Blocked (`witness_missing`). Restore the newest witness copy from sets / off-site. Never create an empty one for a database with history. |
| Copies diverge | Possible tampering | Stop. The owner decides from the audit. |

## Off-site disaster recovery (DEV live; production planned)
**Design (implemented; enabled on DEV):**
- **Destination:** any S3-compatible HTTPS endpoint. Cloudflare R2 is the candidate.
- **Credentials:** `/etc/hyperchat-backup/offsite-<env>.env` (root 0600; the tool refuses anything else).
  - It holds a **backup-only** token scoped to the backup bucket.
  - Never the API's media credential, never in `api.env`.
- **What is uploaded:** only a locally **verified** set of the configured environment.
- **Encryption at rest:** every file is encrypted on the server with GPG to the owner's **public** key.
  - The private key stays offline, so neither the server nor anyone who compromises it can read off-site copies.
  - The provider's own encryption at rest adds to this.
- **In transit:** HTTPS, plus `Content-MD5` on every PUT.
- **Verification:** each object is read back and its SHA-256 compared. `COMPLETE.json` is written last; an off-site set without it is incomplete.
- **Namespaces:** objects go under `prod/<set>/` or `dev/<set>/`. The prefix must equal the environment.
- **No overwrite:** HEAD first, then a conditional `If-None-Match: *` PUT. An existing object is accepted only if its
  **downloaded bytes** hash to the ciphertext this set recorded (object metadata alone never vouches for it); anything
  else is refused.
- **Resumable upload:** GPG encryption is randomized, so a retry must not re-encrypt. Each file is encrypted once into
  the local state directory (`/var/lib/hyperchat-offsite/<env>`, root 0700, the unit's `StateDirectory`; never a
  symlink), with a binding record: environment, database, set, file, plaintext SHA-256, recipient-key SHA-256 and
  ciphertext SHA-256. A rerun reuses that ciphertext and refuses when the local plaintext, the recipient key, the record's
  set or the stored ciphertext changed, or when remote objects exist but the local records are gone (nothing is
  guessed). `COMPLETE.json` also carries the recipient-key hash. The state is removed once the set is complete.
- **Already complete:** a rerun on a complete off-site set checks `COMPLETE.json` (environment, database, set,
  recipient, plaintext hashes against the local set) and verifies every object; it uploads nothing.
- **No deletion:** the tool has no delete call at all.
- **Ransomware and stolen credentials:** deletion must be impossible for the uploader. Use **bucket object lock / retention** (R2 "bucket locks"), e.g. 35 days, plus a lifecycle rule for expiry.
- **What the lock and the token do and do not stop** (Cloudflare's R2 documentation, read 2026-11-28):
  - **Confirmed:**
    - A bucket lock rule blocks **deletion and overwriting** of every object under it for the retention period. A write to a locked key is refused (`409 ObjectLockedByBucketPolicy`), and lifecycle deletion waits for the lock.
    - A lock rule does **not** prevent creating **new** objects, so the bucket's Object Read & Write token can always add new keys, including a whole new set.
    - Changing lock or lifecycle rules needs the account's dashboard or an admin-level token, not the bucket's Object Read & Write token.
  - **Not confirmed by the documentation:**
    - whether the Object Read & Write token may delete objects outside a lock;
    - whether removing a lock rule frees the objects it protected;
    - whether a retention period can be cut short.
    
    Treat these as possible.
  - **So the lock protects history but not authenticity.** Whoever holds the token (a leak, a copy outside the server) could plant a self-consistent "newest" set: the objects only need to be encrypted to the public recipient key. Signing (next item) is what refuses such a set.
- **Signed sets (security audit run-4, NV4-4):**
  - **The signature:** the upload signs the exact `COMPLETE.json` bytes with the environment's own ed25519 key (`ssh-keygen -Y sign`, namespace `hyperchat-offsite`, principal `hyperchat-offsite-<env>`). It uploads the signature as `COMPLETE.json.sig` **before** the marker.
  - **Accepted only when signed:** `list`, `verify`, `fetch` and a re-run of `upload` accept a set only when that signature verifies against the environment's **allowed-signers** file.
    - Unsigned, foreign-signed or re-used signatures are refused, and so is a name that is not a set of this database.
    - `list` reports them under `refused` and never as a set.
  - **Fixed paths:** `/etc/hyperchat-backup/offsite-sign-<env>.key` (private, root 0600, upload only) and `/etc/hyperchat-backup/offsite-sign-<env>.allowed` (public, root, not writable by others). The owner can install them before the code that uses them; the env file is unchanged.
  - **Off-server copy:** the owner keeps the allowed-signers line (one line, public) in their own records, off the server. A recovery takes it from there, **never from the bucket or from a backup**.
  - **Stamps and upload times:** a set whose stamp is later than its provider upload time (plus 10 minutes) is refused, which defeats a future-stamped plant. `verify` reports the upload time (`uploaded_at`).
  - **Limit:** the signing key is on the server. Someone who controls the server as root can sign, so after a server compromise only sets uploaded **before** the compromise are trusted. Choose by `uploaded_at`, which the uploader cannot set.
  - **Sets uploaded before signing (DEV's sets up to the rollout):**
    - They have no `COMPLETE.json.sig`. The tool never accepts them again: `verify` and `fetch` refuse them, `list` reports them under `refused`, and there is no flag that overrides this.
    - **They are not back-signed:** a marker in the bucket cannot prove it is the one this server uploaded.
    - They expire under the normal lifecycle rule (90 days after upload) and stay locked until then.
    - **No gap when signing is enabled:** the rollout takes a fresh signed set in the same window (see *Enable signing on an environment that already uploads* below). An environment therefore always has a restorable signed off-site set from that moment on.
    - **Last resort only (an explicitly flagged manual path, owner decision):** an old set can still be downloaded from the provider console and decrypted offline. Trust it only if the decrypted dump's SHA-256 equals a hash recorded **outside the bucket**, either from the backup's own `backup ok … sha256=<dump hash>` line (journal of `hyperchat[-dev]-pgbackup`, or a local set's `.dump.sha256`) or from the owner's evidence records. Neither `COMPLETE.json` nor the decrypted manifest counts as that record: the token holder could have written both.

**Owner decisions (the questions; the answers follow):**
1. **Storage:** provider and account (R2 or another), a **separate** bucket per environment or one bucket with `prod/` / `dev/` prefixes, and the region / jurisdiction.
2. **Credential:** a token scoped to the backup bucket. Who creates it and where it is kept.
3. **Retention:** retention and object-lock period, and the lifecycle expiry.
4. **Encryption key custody:** who holds the GPG private key, where (offline), the backup of that key, and its rotation. **Without it no off-site copy can be restored.**
5. **Restore drills:** cadence and who runs them.

**Decided:**
- **Storage:** Cloudflare R2, one bucket per environment, in a backup-only account that is separate from the media
  account.
- **Lock and expiry:** object lock of 35 days, lifecycle expiry after 90 days.
- **Credential:** a token per bucket (Object Read & Write, that bucket only).
- **Key:** an offline GPG key per environment, its private half on paper. DEV's key is DEV-only.
- **Signing:** an ed25519 signing key per environment, created on the server. Its private half never leaves the
  server, and the owner keeps the public allowed-signers line off the server.

**Enable [APPROVAL]:**
1. **Owner:** installs `/etc/hyperchat-backup/offsite-<env>.env` from `deploy/backup/offsite.env.example` (root 0600) and the environment's **own** public key file:
   - DEV: `backup-recipient.asc`;
   - production: `backup-recipient-prod.asc`, so the two environments never share or swap a key.
   
   **The signing key**, created as root on the server:
   ```
   ssh-keygen -q -t ed25519 -N "" -C hyperchat-offsite-<env> -f /etc/hyperchat-backup/offsite-sign-<env>.key
   printf 'hyperchat-offsite-<env> namespaces="hyperchat-offsite" %s\n' "$(cut -d' ' -f1,2 /etc/hyperchat-backup/offsite-sign-<env>.key.pub)" > /etc/hyperchat-backup/offsite-sign-<env>.allowed
   chmod 600 /etc/hyperchat-backup/offsite-sign-<env>.key; chmod 644 /etc/hyperchat-backup/offsite-sign-<env>.allowed
   cat /etc/hyperchat-backup/offsite-sign-<env>.allowed
   ```
   Copy the printed line, which is public, into the owner's records. Without it, a recovery cannot tell genuine sets from planted ones.
2. **Units:**
   - Install the units, a `hyperchat[-dev]-offsite.timer.d/schedule.conf` drop-in with the approved time, and an `alert.conf` drop-in (`OnFailure=hyperchat-offsite-alert@%n.service`).
   - **The alert:** `deploy/backup/hyperchat-offsite-alert@.service` and `-ok@.service` run `deploy/backup/hyperchat-offsite-notify` (installed as `/usr/local/sbin/hyperchat-offsite-notify`) as a sandboxed DynamicUser. The failed unit's result comes from systemd's `$MONITOR_SERVICE_RESULT` and `$MONITOR_EXIT_STATUS`, because `systemctl show` returns nothing in that sandbox. The label names the environment: `[DEV off-site backup]`, or `[PRODUCTION backup]` for production units.
   - The repo timer times are placeholders: set the time outside the maintenance windows, after the environment's backup.
3. **Production also:** the same `OnFailure=` drop-in on `hyperchat-pgbackup.service`. When production's backup fails, `--latest` re-verifies yesterday's complete set and succeeds, so the off-site unit alone never reports a stale copy.
4. **First upload:** `systemctl start hyperchat[-dev]-offsite.service` once by hand, then `verify` and `list`.
5. **Restore check:** the owner downloads that first set and checks the signature on their own PC, with the allowed-signers line from their records:
   ```
   cmd /c "ssh-keygen -Y verify -f allowed -I hyperchat-offsite-<env> -n hyperchat-offsite -s COMPLETE.json.sig < COMPLETE.json"
   ```
   The `cmd` redirect passes the exact bytes. The result must be `Good "hyperchat-offsite" signature…`. Then the owner decrypts offline and checks the hashes against `COMPLETE.json` and the manifest.
6. **Then:** `systemctl enable --now hyperchat[-dev]-offsite.timer`.

**Enable signing on an environment that already uploads (DEV) [APPROVAL], one window:**
1. **Before** the release with signing is deployed, create the environment's signing key (step 1 above) and record its allowed-signers line.
   - An older release ignores the key files, so this can come first.
   - A release with signing but without the key refuses every upload, and the off-site alert fires.
2. **Deploy** the release (its own runbook).
3. **At once, take a fresh signed set.** The newest local set already has an unsigned off-site copy, which can never be accepted or overwritten.
   - `systemctl start hyperchat[-dev]-pgbackup.service` makes a new local set. On DEV, the S0-6 monitor reports it as an expected `OFF_SCHEDULE_RUN` warning.
   - `systemctl start hyperchat[-dev]-offsite.service` then uploads it signed.
4. **Check** before the window closes:
   - `offsite verify --set <new set>`: exit 0, `signed_by` is the environment's principal.
   - `offsite list`: the new set under `sets`, and the pre-signing sets under `refused` as `offsite_set_unsigned`.
   - `offsite fetch --set <new set> --to <new dir>`: then `ssh-keygen -Y verify` of the fetched `COMPLETE.json` passes, and fails on a copy with one byte changed and on the signature of another set. This changes local copies only, never the bucket.
   - Delete the fetched directory.
5. **Afterwards:** the next scheduled run signs as usual. Until the first signed set exists, the environment has no off-site set the tool accepts, which is why step 3 is in the same window.

### Production tools tree
Production's off-site unit runs from `/opt/hyperchat-backup-tools/current`, not from a production release.
- **Why:** a release lacking the tool must not keep production without off-site copies, and an API deploy or rollback
  never changes the backup path. This is the same reason the backup script is an installed copy.
- **Contents of `releases/<commit12>/`:**
  - `app/__init__.py` and `app/backup/{__init__,sets,offsite}.py` (`git archive` of a merged commit; `offsite.py` imports only `sets.py`, the standard library and boto3);
  - a `python3.14` venv with exactly the boto3 closure of `backend/requirements.txt` (boto3, botocore, jmespath, python-dateutil, s3transfer, six, urllib3), wheels only, every file compared with the DEV release's venv;
  - a `SOURCE` file: commit, file hashes, pins.
- **Ownership:** root-owned, nothing secret, and no unit but `hyperchat-offsite.service` uses it. The unit runs `python -B`, and `ProtectSystem=strict` keeps the tree read-only.
- **Upgrade [APPROVAL]:** a new `releases/<commit12>`, then the `current` link switched.
- **Rollback:** the link back, or the tree removed, once no unit references it.

## Recovery point and limits (honest)
- **RPO:**
  - **Local:** up to 24 hours (nightly logical dumps; no WAL archiving or point-in-time recovery).
  - **Off-site:** one more day of exposure until its copy runs.
  - Everything after the last set is lost on restore. That includes payments recorded by webhooks: Razorpay keeps its own record, see below.
- **RTO:** the time to provision PostgreSQL and the release, plus the restore (minutes for today's sizes; measure it in drills), plus credential and DNS work.
- **A database restore restores only the database.** It does not roll back or restore:
  - R2 media objects (separate bucket; uploads after the backup stay, deleted ones are not recreated);
  - Razorpay (payments captured after the backup exist at Razorpay but not in the restored database: reconcile from the Razorpay dashboard / webhooks before reopening donations);
  - Didit decisions (`docs/kyc-rollout.md`: a lost decline can revive an approval until Didit sends a new result);
  - Pusher, Telegram or Discord messages already delivered;
  - sent emails;
  - credentials in `api.env` / `stepup.env`;
  - authority changes made after the set (sessions, roles, deactivations and linked-account changes of any user,
    D11 email recoveries and the Google identities they removed, passwords, passkeys, OBS tokens, partner keys,
    invites, moderators, owners, suspensions, Didit revocations, the step-up state, the auto-activation switch): every
    runbook below ends the sessions and re-applies or rotates the rest ("After every whole-database restore").
- **Backups contain personal data** (users, donations, KYC metadata) and the stored hashes of secrets. Access to sets, off-site objects and the GPG private key is as sensitive as the database.

## Runbooks
Every step that changes a server is **[APPROVAL]**. "Read-only" steps can run any time.

### After every whole-database restore: re-apply authority changes (mandatory)
Owner decision 2026-11-28 (security audit run-4, NV4-2). A restore puts back every authority row as it was at the
set's `created_at` (its manifest). The KYC witness catches only restrictions, grace and the enforcement state, plus
creator suspensions and Didit account revocations once its history has started (migration 0045). Everything else
below is undone silently, so **before any service starts [APPROVAL]**, for the window from the set's `created_at`
to the loss, re-apply each change or rotate the whole class. `restore_check` keeps `authority_reapply_required` in
`live_operation_blockers` to say so.

Where the changes are recorded:
- the API's JSON security events (`journalctl -u hyperchat[-prod]-api`);
- the readable remains of the damaged database (corruption case);
- Discord alerts, including `authority_changed` (ids and codes only), which the API raises for every role,
  deactivation and linked-account change, every D11 email recovery and every Custom Soundboard eligibility
  revocation: they are kept off the server, so they survive a VPS loss;
- the owner's notes and support records.

On a VPS loss the journal is gone too: re-apply from the Discord alerts and the owner's records, and use the "no
complete record" column for anything they do not cover (for example changes made before `authority_changed`
existed, or an alert that was never delivered: `GET /api/v1/admin/alerts?delivered=false` on the damaged database).

Agency, payout-batch, payout-export and settlement-import events written by a release before the security-log fix
(`backend/app/security/audit.py`, `_CHECKED`) carry the admin and the time but NOT the agency, affiliation, invoice,
batch, file hash or row count: for those lines read the damaged database's remains or the off-site copies, and treat
an old `payout_export_delivered` line with no batch as "some batch was exported": export nothing until the owner names
it. A line with `refused_fields` had a value the logger refused; only the field's name is kept.

| Undone by the restore | Re-apply from | With no complete record |
|---|---|---|
| Sessions | (the sessions step: every restored session of creators, administrators and agency owners is ended) | same |
| Role, deactivation and linked-account (`streamer_id`) changes, for **any** user, not only admins | `authority_changed` alerts (code `user_updated`: the user id, which fields changed and their new values); `user_updated` events (field names only) | review every `role = 'admin'` row against the owner's list, and every active creator owner and every account with `streamer_id` set against the owner's records; deactivate or unlink any the owner does not confirm (a deactivated owner's creator takes no donations once KYC enforcement is active) |
| D11 email recoveries (the old address and the old Google identities are back) | `authority_changed` alerts (code `email_recovered`: the user id only; no address is logged anywhere) and the owner's support record of the new address: run the recovery again (`PUT /api/v1/admin/users/{id}/email`), which again burns reset links and removes identities | for each such account the owner cannot confirm: `is_active = false` until its holder proves the account through support; the sessions step alone does not stop the old address holder from signing in again |
| Custom Soundboard eligibility revocations (`soundboard_enabled` is back, and with current terms accepted the soundboard is usable again) | `authority_changed` alerts (code `soundboard_revoked`: the creator id); `soundboard_eligibility_changed` events (`reason=revoked`): revoke again (`PUT /api/v1/admin/creators/{id}/soundboard`) | revoke eligibility for every creator (`soundboard_enabled = false`) and grant it again only to the creators on the owner's list |
| The auto-activation switch (migration 0042) | `onboarding_settings_events` in the damaged database's remains; the owner's record | `restore_check` lists `auto_activation_on_after_restore` when the restored set has it on: turn it off before any service starts, and on again only on owner approval |
| Passwords changed after the set (the old hash is back) | resets: `password_reset_completed`; a successful change logs no event | every admin: `password_hash = NULL` (they reset by email); tell users to change theirs again |
| Agency owners' passwords changed after the set (the old password works again; the sessions step does not stop a new sign-in with it) | `agency_password_reset_completed` events (they name `agency_account_id`): make each named account's password unusable, as postgres: `UPDATE public.agency_accounts SET password_hash = 'unusable: reset after a restore' WHERE id = '<agency_account_id>'`; the owner then resets it by email | the same statement without `WHERE`, for every agency account; tell the agencies to reset |
| Passkey revocations and recoveries | the operator's records; the rights list printed before the restore | `python -m app.stepup.operator recover` for every admin |
| OBS-token revocations | (the OBS links step: every restored link is ended, always) | same; creators make new links |
| Records of the admin account history (0114; those written after the set are gone) | the security log lists the same actions for that time | keep the gap: never write them back into `admin_account_events`, they would look like original records |
| Partner-key revocations | the rights list printed before the restore (it names the partner of each key); `partner_key_revoked` events (they name the partner, not the key) | end each with the emailed links step (`--partner-key <id>`); if it is not certain which were revoked, name every working key and issue new ones |
| Invite revocations | (the emailed links step: every open invitation, reset link and confirmation link is ended, always); `invite_revoked` events name the invitations to leave ended | same; invite again only whoever still needs it |
| Agency affiliation refusals | `agency_affiliation_resolved` events with `reason=refused` (they name the affiliation) | refuse each again: `POST /api/v1/admin/agency-affiliations/{id}/resolve` with `decision: refuse` |
| Agency partnership terminations | `agency_affiliation_terminated` events (they name the affiliation and the cause); the rights list printed before the restore (the state, not the cause) | terminate each again: `POST /api/v1/admin/agency-affiliations/{id}/terminate` with the recorded cause |
| Agency termination requests (0120; a request, a withdrawal and a refusal are database records a restore can undo: a request made after the set is gone, a request withdrawn or refused after it is open again; an approval is a partnership termination, re-applied by the row above) | `agency_termination_requested`, `agency_termination_withdrawn` and `agency_termination_request_decided` events (they name the request, the side and the outcome; an approval also logs `agency_affiliation_terminated` with the cause `agency_request` or `creator_request`) | terminate each approved partnership again with that cause (`POST /api/v1/admin/agency-affiliations/{id}/terminate`; any request still open for it closes with it); for a request made after the set, ask the requester to ask again; for one withdrawn or refused after it, the administrator decides again from `GET /api/v1/admin/agency-termination-requests` |
| Agency closures | `agency_closed` events (they name the agency and the cause) | close each again: `POST /api/v1/admin/agencies/{id}/close` with the recorded cause (the event names it; it re-terminates partnerships and re-revokes invitations and sessions) |
| Agency suspensions (0080; a for-cause suspension or closure also opens a for-cause hold, and the owner's for-cause decisions and hold releases are database records a restore can undo) | `agency_suspended` and `agency_closed` events (they name the agency and the cause) | suspend each again: `POST /api/v1/admin/agencies/{id}/suspend` with the recorded cause; the owner re-records any for-cause decision or hold release made after the backup from the owner's own records |
| Agency classifications (0108: a restore can make an agency unclassified, or real again, in the public figures and in later platform reports, 0151) | `agency_classified` events (they name the agency; `reason` is the value) | set each again: `POST /api/v1/admin/agencies/{id}/classification` with the recorded value |
| Creator classifications (0110: a restore can make a creator unclassified, or real again, in the public figures and in later platform reports, 0151) | `creator_classified` events (one per creator, by `streamer_id`; `reason` is the value) | set them again in lists of at most 100: `POST /api/v1/admin/creators/classification` with the recorded value |
| Commission releases (0113; a lost release means the commission is held again, the safe side) | `agency_commission_released` events and alerts (agency, release id and count) | release each again on the agency's page; the list there shows what is held |
| Agency invoice invalidations and threshold raises (an invalidated invoice is `approved` again, a raised threshold is lower again) | `agency_invoice_decided` events with `action=invalidate` and `agency_invoice_threshold_set` events (they name the invoice or agency) | first record every lost agency payment again (below): an invoice whose payment record was lost could otherwise be invalidated and its commission paid twice. Then invalidate each again and re-set each threshold from the owner's records; invoice PDFs live in the private invoice bucket, outside the database backup |
| Lost refunds and disputes the owner recorded (0157), and every refund or dispute event after the set | `payment_reversal_recorded` events (they name the donation and how many were recorded) | **before any service starts, as the owner:** `INSERT INTO public.payment_full_check_marks (reason) VALUES ('<incident>: restored from the set of <time>');` Both payout gates then stay closed (`reconciler_gap`) until the monitors have listed every refund and dispute since the first paid payment again, one day of history per run. Record each lost one again (`docs/operations/lost-payment-webhooks.md`, section 3) |
| What two administrators said about a closed dispute, and the list of persons (migration 9159, a placeholder number: a restore drops the entries made after its point; a donation whose confirmation is lost is blocked again, and a deduction it made may be missing) | the owner's own list of persons, and the evidence each report names | **before any payout step:** the database owner enters the persons again (`administrator_person_set`), first; then both administrators report and confirm each case again |
| Payout batch rejections (shadow, migration 0090: a rejected batch is open again and its voided instructions count as paid again) | `payout_batch_rejected` events (they name the batch) | **after** the payout confirmation below (0150 refuses it before) and before any approval, reject each batch again that is still open: `POST /api/v1/admin/payouts/batches/{id}/reject` with a reason; a batch past its approval window is expired by the next walk anyway. Also re-record the payout approver row if the owner changed it after the backup (schema owner, owner-run SQL in PR #282) |
| Settlement imports (0094; shadow evidence: a restore drops the batches imported after its point, and their matches and reconciliations with them) | `ledger_settlement_imported` log lines (provider, sha256, rows) and the custody store: the owner's encrypted originals, each named by its SHA-256 (`docs/ledger-settlements.md`) | re-import each lost file from the custody store with `expected_sha256` = its name: a file that does not hash to its name, or whose name is not a SHA-256 the custody store holds, is never imported (`sha256_mismatch`); then, as the owner, `SELECT public.ledger_settlement_rematch(NULL, NULL)` and `SELECT public.ledger_settlement_reconcile('razorpay', NULL)` (and `'stripe'`), then `SELECT public.ledger_fx_shares_settle_pending(1000)` after `SELECT public.ledger_fx_settle_pending(1000)`, each until it settles nothing more (0098, 0122: the lost records and final shares are written again from the same evidence, with the same figures). Until then those payments read as unsettled and those donations are withheld from payouts (L-FX-1) |
| Settlement receipts (0094, 0124; the owner's bank receipts have no file here, only their documents' SHA-256s: a restore drops those recorded after its point) | `ledger_settlement_receipt_recorded` log lines (provider and time only, never an amount or a reference); the bank statements are the record | re-enter each from the statement with the recorded owner's passkey (`POST /api/v1/admin/ledger/settlements/receipts`, see `docs/ledger-settlements.md`); a bank reference is unique, so a repeat is refused rather than doubled; until then the settlement reads `no_receipt` or `late`, a status with no payout effect |
| Settlement transfers (0124: closed, so none exists until a later migration opens the record; a restore would drop those recorded after its point) | `ledger_settlement_transfer_recorded` log lines (time and user only) and the owner's documents | re-enter each from its documents with the recorded owner's passkey (`POST /api/v1/admin/ledger/settlements/transfers`); a bank reference is unique, so a repeat that names one is refused. No payout effect: no figure reads them |
| Platform reserve records (migration 0101; the owner's entries have no file or route: a restore drops the limits and movements entered after its point) | the owner's approvals and the evidence files they name (each movement holds the file's SHA-256) | re-enter the limits, then each movement **in order, as the owner, with psql**, with its original approval reference (see `docs/ledger-settlements.md`): one that survived answers `already_recorded` and is not doubled. No payout effect: no figure reads them |
| Creator reserves (migration 0150: a restore drops the steps recorded after its point, so less may be held back) | `ledger_creator_reserve_recorded` log lines (creator, step and administrator, never a value), the owner's evidence files and the register kept outside the database, which must hold the original time of each step | the recorded owner records each missing step again, in order (`POST /api/v1/admin/ledger/creators/{id}/reserves`), **before** the confirmation below. Give each its original time from the register (`recorded_at`): a reserve depends on what had arrived by then. The passkey approves that time too, and it is accepted only before the confirmation |
| Creator adjustments (migration 0150: a restore drops those recorded after its point) | `ledger_creator_adjustment_recorded` log lines (creator and administrator, never a value), the owner's evidence files and the register, which must hold for each its original time, the deduction a credit names, and a write-off's debts and held-back items (`covers` in the adjustments list), and for a decision on a write-off that was too high (a deduction with `resolves_id`, or `left_with_creator`) the write-off it names | the recorded owner records each missing one again (`POST /api/v1/admin/ledger/creators/{id}/adjustments`), also **before** the confirmation, with its original time (`recorded_at`), for a credit the deduction it names (`undoes`), for a decision on a write-off that write-off (`resolves`; the write-off itself first, then its decisions and their credits in their original order: together they are never above the write-off), and for a write-off the debts it covered and the items that were held back then (`covers`). **The answer gives the record's new number (`id`), which can differ from the old one.** Write it beside the old one in the register, and use the new one wherever a later record names it: in `undoes`, `follows`, `resolves` and the debts of kind `adjustment` in `covers`. So enter a deduction before the records that name it. An adjustment that survived keeps its number. One that survived answers `already_recorded` and writes nothing. The notes on debts that stand again are never entered: they are calculated again. Compare them with the register and list each difference for the owner |
| Payout confirmation after a restore (migration 0150) | `ledger_payout_restore_confirmed` log lines (administrator) and "Payout confirmation after a restore", below | the recorded owner, last |
| Payout exports (migration 0097: a restore forgets that a batch was exported, so a second export of the same batch becomes possible) | `payout_export_delivered` security log lines (they name the batch and its sha256) and the off-site copies of `ledger_payout_exports` | compare the log with `exports` **before** the confirmation below, also for a batch the restored database does not know: if one export is missing, the owner does **not** confirm. A lost export cannot be entered yet, so payouts stay closed until a later migration can record it |
| Creator platform-fee changes (0067: a restore drops a rate set after its point, so later donations are posted at the creator's earlier fee) | `ledger_creator_fee_rate_set` events (they name the creator and the admin, not the fee); the fee, its start and the reason from the owner's records | set each again **before the ledger poster runs**: `POST /api/v1/admin/ledger/creators/{id}/fee-rates`. It starts at the earliest now: a donation created in between keeps the earlier fee, so list those for the owner |
| Agency payment records (a payment recorded after the backup is gone: the invoice reads approved again, `agency_invoices_payable` lists it and it could be PAID TWICE) | `agency_invoice_paid` events after the backup (they name the invoice) | **the first action after a restore.** Turn the agency payment switches on only for this (`HYPERCHAT_AGENCY_PAYMENTS_ENABLED=true` and a `payments` switch record turned on; the record call needs both, and the switch can be turned on only while `agency_payment_safeguards_missing()` answers an empty list), record each payment again from the bank statement (`POST /api/v1/admin/agency-invoices/{id}/payment` with the same date, method and reference), and make no agency payment or payout batch until every lost payment is recorded again (a payment that was later voided or corrected is recorded, voided and corrected again, in event order, per invoice; each void answers the id of the voided record, which the correction then names). Reference check: a reference whose payment record was lost is unknown to the restored database and could be recorded on a DIFFERENT invoice; check every reference in the bank statement against its invoice before recording it. Then turn the switches off again |
| Agency payment corrections (a correction recorded after the backup is gone: the invoice reads approved again with its reference voided, so it could be PAID TWICE) | `agency_invoice_payment_corrected` events after the backup (they name the invoice) | in the same first-action window and before any agency payment: after the original payment and its void are re-applied, record the correction again: `POST /api/v1/admin/agency-invoices/{id}/payment/correct` with `corrects_payment_id` (the id the re-applied void answered), the reference the correction carried and a reason (from the incident record; say that it was re-applied after a restore). The reference stays bound to its invoice in any restored state, live or voided, so no other invoice can take it meanwhile |
| Agency payment voids (a voided payment is live again; the invoice reads paid; its reference is live again, so no other invoice can take it) | `agency_invoice_payment_voided` events (they name the invoice) | void each again: `POST /api/v1/admin/agency-invoices/{id}/payment/void` with the recorded reason, before any correction of it and in the same first-action window (a void needs both payment switches on, as the payment does) |
| Agency verification revocations (a revoked verification is current again; approvals and payments would pass) | `agency_verification_revoked` events (they name the agency) | revoke each again: `POST /api/v1/admin/agencies/{id}/verification` with `action=revoke` and the recorded reason (needs an administrator's passkey in every state, 0133) |
| Stored emails (migration 0112: the set may say `waiting` for an activation or Partner application email that was sent after it) | nothing to re-apply | **before the worker starts, as the owner:** `SELECT public.email_delivery_restart();` It marks what is open as `unknown` and starts anew, so nobody gets an email twice. Also before going forward again after a rollback to a release without 0112 |
| Settlement sync switch-offs (0156: the switch comes back as it was at the backup's point, so a provider the owner switched off after it is on again) | `ledger_settlement_sync_switched` events (they name the provider, `enabled` and the owner) | **before the sync unit's timer is started again**, check each provider in the status view; switch off again each one whose latest event after the backup's point has `enabled` false: `POST /api/v1/admin/ledger/settlements/sync/switch` with `enabled: false`, a reason and the owner's passkey |
| Moderator removals | `moderator_removed` events | review each creator's moderators with the creator |
| Owner transfers | `creator_owner_transferred` events | transfer again from the owner's records |
| Creator suspensions | `creator_status_changed` events; witness lines once its history started | suspend again |
| Didit account revocations | `etl.kyc_provider_account revoke` output; `witness-sync` lines | revoke again |
| Step-up enforcement state | the newest manifest's `stepup_enforcement` of any set, local or off-site, or the owner's record | treat it as `active`: re-activate before any admin write |

**Step-up state.** Run `restore_check --expect-stepup <draft|active>` with that newest record:
- without it, `stepup_state_unconfirmed` stays a blocker;
- `stepup_enforcement_behind` means the restored set predates activation, so admin writes would lose step-up until the state is re-activated.

`restore_check` also checks that the restored state matches the set's own manifest (`stepup_matches_manifest`).

### Transcription after a restore (mandatory, every kind of restore; migration 0116)
A donation gets at most 3 transcription requests and 3 provider calls, for good. A restore loses the records made after
the set, and a set from before 0116 has none. So the history counts as used up: **every donation in the restored
database is excluded for good** (owner decisions 2026-12-15, Q-88). Transcripts in the set stay readable; voice messages,
playback and donations are not affected.

The database notices most restores by itself and answers "stopped": another server, another database,
`pg_restore --clean`, point-in-time recovery, a promotion, and a set from before 0116. It **cannot** notice a disk or VM
snapshot, a copy of the data files or a data-only restore into existing tables. Therefore these steps are not optional.
If a proof fails, leave the key out and the worker stopped.

| Step | What | Proof |
|---|---|---|
| 1 | Before the restore: stop the API with its socket, and the worker, and take `HYPERCHAT_SARVAM_API_KEY` out of the environment file **[APPROVAL]** | All three units are inactive; `grep -c '^HYPERCHAT_SARVAM_API_KEY=.' <file>` prints 0 (never print the value) |
| 2 | Restore the set. If it is older than 0116, upgrade it to the release's revision | `alembic current` shows that revision |
| 3 | As the owner role: `SELECT public.transcription_state()` | `stopped` is true. If it is false, the restore was not noticed (a snapshot): record it and go on |
| 4 | As the owner role: `SELECT public.transcription_restart()` **[APPROVAL]** | `transcription_state()`: `restarted_at` is later than the restore, `stopped` is false and `donations_after` is 0 |
| 5 | Start API and worker, still without the key; after a database restore only once the sessions and OBS links steps have exited 0 | A transcription request answers 503 |
| 6 | Put the key back only with a separate approval **[APPROVAL]** | The written approval |

- **First activation:** steps 3 to 6. All voice messages received before it are excluded for good.
- **A planned move** by dump and restore, or `pg_upgrade`, stops transcription too.
- **Going back to an older release:** take the key out first (step 1). Keep the database at 0116: the older worker gets no
  transcription job, and the records stay. The downgrade of 0116 refuses while a request or call is recorded; that is
  intended, so never delete records to force it.
- **A release older than 0116 on a database older than 0116** knows no limit. Never give it the key.

### Which databases belong to the environment
A restore works on one database, and every other database of the environment must be closed to the services. A database
**belongs to the environment** when a HyperChat role owns it or a HyperChat login role may connect to it. PostgreSQL
answers that; there is no list of names to keep and no option to leave a database out. PostgreSQL's own databases are
recognised by their number, not by their name. The sessions step and the OBS links step apply the rule by themselves and
change nothing when they refuse (exit 2). To see the same answer without them (read-only), start
`sudo -u postgres psql -X -p <cluster port> -d postgres` and give it:

```sql
SELECT s.*, s.owner LIKE 'hyperchat%'
            OR EXISTS (SELECT FROM unnest(s.may_connect) AS r WHERE r LIKE 'hyperchat%') AS belongs
FROM (SELECT d.datname::text AS name, d.oid::bigint AS oid, pg_get_userbyid(d.datdba)::text AS owner,
             d.datconnlimit AS connection_limit, d.datconnlimit IN (0, -2) OR NOT d.datallowconn AS closed,
             ARRAY(SELECT r.rolname::text FROM pg_roles r
                   WHERE r.rolcanlogin AND has_database_privilege(r.oid, d.oid, 'CONNECT') ORDER BY 1) AS may_connect,
             ARRAY(SELECT DISTINCT a.usename::text FROM pg_stat_activity a
                   WHERE a.datid = d.oid AND a.usename LIKE 'hyperchat%' ORDER BY 1) AS connected
      FROM pg_database d WHERE d.oid >= 16384) s
ORDER BY s.name;
```

| `belongs` | `closed` | What it is | What to do |
|---|---|---|---|
| `t` | `f` | the restored database, and only that one | go on |
| `t` | `f` | any other: the old database, a leftover of an earlier restore, a scratch copy | close it as in "Database corruption", step 1, once it is clear what it is |
| `t` | `t` | closed | go on only if `connected` is empty (`{}`) |
| `f` | any | not used by HyperChat | nothing; the steps list it in their answer |

- **A database of another environment on the same server belongs too:** its roles have the same names. Stop and ask the
  owner. Never close it for this restore.
- **An unrelated database that every role may connect to** (`PUBLIC`) belongs as well, because the services could open it.
  Its owner withdraws that right (`REVOKE CONNECT ON DATABASE "<name>" FROM PUBLIC`) **[APPROVAL]**.
- **`may_connect` shows every login role that can connect,** not only HyperChat's. Superusers (`postgres`) are in every
  line. A name you do not expect: stop and ask the owner before going on.
- **What the closing covers:** every login of the services, `hyperchat_migrator` included. A superuser (`postgres`) is not
  held by it: during a restore use `postgres` only for the commands of this page.

### Payout confirmation after a restore (mandatory, every kind of restore; migration 0150)
Payouts stay closed in a restored database until the recorded owner has compared its reserves, adjustments, exports and
voided lines of exported batches with the last records and confirmed them. Until then no payout is calculated, no
batch is closed, expired or rejected and no line is voided. Do it after every kind of restore, whatever `confirmed`
shows. It is the last step: the authority changes, the missing reserve steps and adjustments above, the comparison of the
payout exports and the check of the moderation decisions (step 3) come first.

| Step | What | Proof |
|---|---|---|
| 1 | `GET /api/v1/admin/payouts/restore-confirmation` | `intact` is true. If it is false, a record is missing or changed: stop and find the cause. `decided_above` lists each write-off where more was decided than is too much by the restored facts: look for a lost approval, credit or booking. It does not refuse the confirmation |
| 2 | Compare `reserve_steps`, `adjustments`, `exports`, `exported_voids` and `fingerprint_sha256` with the last values kept outside this database, the two lists with the evidence files, and every `payout_export_delivered` line (batch and sha256) with the exports | The written comparison, with the check of step 3; its SHA-256 is the evidence of step 4 |
| 3 | Check the moderation decisions made after the restore point against a source outside the restored database, for example `moderation_actions` of the replaced database while it can still be read. Reject each donation again whose rejection is missing. Then repeat step 1: its values are the ones to confirm | The written check: the source, its time range and the donations rejected again. **Without a source there is no confirmation** |
| 4 | The recorded owner confirms with the passkey: `POST /api/v1/admin/payouts/restore-confirmation` with the values of step 1 **[APPROVAL]** | `confirmed` is true and `last_confirmed_at` is now |

- Keep the values of step 1 outside the database after every new reserve step, adjustment and export, together with the
  original time of each step and adjustment. A value that is higher
  outside means a lost record: do not confirm.
- A confirmation opens no payout: every other gate stays (`docs/payout-execution-gate.md`).

### Database corruption (server alive)
Before **planned** work, first `bash <checkout>/deploy/tools/restore-services.sh <dev|prod> look`. It changes nothing. Go on only
if it ends with `READY`: then a stop knows which database is in use, and every installed service opens that one. If the API does
not run, start it first and look again: after the stop nobody can tell any more. In an emergency do not wait for it: stop.
`stop` asks PostgreSQL about each database before it stops anything; if PostgreSQL hangs, that takes about 20 seconds for each question, and the services run meanwhile.

1. **Contain:**
   - **Stop and lock [APPROVAL]:** as root, from a checkout of the deployed commit (`<checkout>` below), and keep the output:
     `bash <checkout>/deploy/tools/restore-services.sh <dev|prod> stop`.
     It writes down which units are enabled and which databases exist, then locks, stops and disables every unit that opens the database (API, verifier,
     worker, monitors; sockets and timers too), and checks the result. Only exit 0 with the last line `LOCKED` lets you go on. It prints each command with its result.
     - `NOT LOCKED` (exit 1): the `FAIL` lines say why. The units are stopped as far as that was possible. Repair it and run `stop` again.
     - `REFUSED` (exit 2): nothing was changed, for example because the API listens in a way the script does not know. Stop and ask.
     - **It can be repeated,** also after an interruption or a reboot: it completes what is missing. The list of enabled units is
       the one of the first stop until the restore is finished (step 6); a second stop never changes it.
     - If it prints `which databases exist is not written down`, the services are down all the same, but nothing can be restored or
       started: when PostgreSQL answers again, run `stop` once more.
     - **It also says which database was in use,** and that decides what `start` accepts later:

       | It prints | What leads on |
       |---|---|
       | `the database in use is known` | `start` with it, or `restore` |
       | `it is NOT KNOWN which database is in use` and why | `restore`, or `original` ("Going back", below) |
       | `a new server` | only `restore` |
     - Only if the script cannot be used on this host: "Stopping and starting without the script (fallback)", below.

     **What the lock does:** systemd refuses to start these units once they are stopped, whether typed, by a request to the API's
     socket, by a timer or at boot. It does not hold a unit that is still running: `stop` stops those, and `check` fails while any
     unit is active. If `stop` was interrupted, run it again. `LOCKED` also means that the lock, the disabled state and the list
     of enabled units are on disk, and that no service counts exit code 1 as a success (`SuccessExitStatus=`), because the lock's condition ends with that code, or restarts by itself. Without the lock the next request that nginx passes on would start the API, and on a restored database it would
     accept every session of the backup, the ended ones included. Visitors get an error from nginx until step 6.
   - **The check stands in front of every restore command:** `bash <checkout>/deploy/tools/restore-services.sh <dev|prod> check && <command>`.
     It changes nothing and can run at any time. The command after `&&` runs only while every unit is locked, stopped and
     disabled, nothing listens for the API, and the journal shows no start of the API since the stop. Never type the command
     without it. If the check fails, run `stop` again and tell the owner before going on. Never take a lock off by hand: only
     `start` does that, in step 6.
   - **Close the old database [APPROVAL]:** the services can then no longer open it, however they are started. `<old database>`
     is `HYPERCHAT_DB_NAME` in the environment's `api.env`. First write down its limit, then close it:
     `sudo -u postgres psql -X -p <cluster port> -d postgres -Atc "SELECT oid, datname, datconnlimit FROM pg_database WHERE datname = '<old database>'"`,
     then `sudo -u postgres psql -X -p <cluster port> -d postgres -c 'ALTER DATABASE "<old database>" CONNECTION LIMIT 0'`.
     The first command again must now show `0`. Connections that were already open stay open, so nobody may be connected any more; this prints no line:
     `sudo -u postgres psql -X -p <cluster port> -d postgres -Atc "SELECT pid, usename, backend_start FROM pg_stat_activity WHERE datname = '<old database>' AND usename LIKE 'hyperchat%'"`.
     If it prints one, a service is still running: find and stop it, do not go on. Close every other database of the environment too
     ("Which databases belong to the environment", above). Such a database may have a limit of its own (`hyperchat_restore_test` on
     DEV, for example): write that down too and put it back at the end.
     **If nothing was restored** and the old database stays in use: put the limit that was written down back
     (`CONNECTION LIMIT -1` if it was `-1`), and only then start the services with the script's `start` and the old database's
     oid, as in step 6. Once `restore` (step 3) has begun: "Going back", below.
   - **Two more checks, by hand:** the script looks at the units of its own environment, not at the other environment on a
     shared host or at an API that somebody started without its unit. So, just before the restore (step 3) and just before and
     just after the sessions step (step 5):
     - `grep -H '^HYPERCHAT_DB_\(NAME\|PORT\)=' /etc/hyperchat*/*.env` shows which database every service opens. No line
       may name the restored database before the switch, and after it no line of the other environment;
     - once the restored database exists, nobody else may be connected to it. This prints no line (it shows only that moment):
       `sudo -u postgres psql -p <cluster port> -Atc "SELECT pid, usename, backend_start FROM pg_stat_activity WHERE datname = '<restored database>'"`.

     If one of these checks fails before the sessions step has exited 0, run `stop` again and tell the owner. If the API could reach
     the restored database, it may have served sessions of the backup: the sessions step ends them, but not what was
     done with them, so read the security log for that time.
   - Keep the damaged cluster: never delete it before the restore is verified.
   - Take a dump of what is readable, if possible.
2. **Choose a set:**
   - Run `restore_check` on the newest set (read-only, scratch).
   - If it is not valid, use the next one.
3. **Restore [APPROVAL]:**
   - Into a **new** database on the environment's cluster, with that cluster's own tools and the roles of `deploy/postgres/roles.sql`. **Only with this command:**
     `bash <checkout>/deploy/tools/restore-services.sh <dev|prod> restore <directory>/<set> <restored database>` (`<set>`: the name without `.dump`).
     It checks the lock and the set, shows how old the set is and which newer ones lie beside it, and **asks you to type the time of the
     set**: everything after that time is lost, so read it. It needs a terminal, and no program may answer. Then it makes the database with `deploy/postgres/setup_cluster.sh` (this sets the owner and lets only the
     service roles connect; the set does not hold these rights), restores with the cluster's own `pg_restore`, and writes down which database it made.
     `start` accepts no other one: not the old one, and not one that was made by hand. Only exit 0 with the last line `RESTORED: <oid>` counts.
     If the name is taken it refuses. Drop that database only if the script says that it is empty **[APPROVAL]**.
     A restore that failed or was interrupted leaves a database that counts as open: close or delete it **[APPROVAL]**, then run the command
     again with another name. Until one is complete, no database can be started.
   - **Never load a set by hand** into a database of the environment: that makes the tables anew, and `start` refuses.
     It also refuses if a table is missing that was there at the stop or at the end of `restore`. A migration that adds tables does no harm. After a
     downgrade below the version of the stop, the list of tables from an earlier stop or restore counts: the newest one from that version or before.
     If there is none, `start` looks only for the few tables that it always wants, and says so with `NOTE: after a downgrade`: then compare the protected objects before
     anybody is let in. Keep `/var/lib/hyperchat-restore/<env>.databases.last`: the earlier lists are in it.
     Triggers, functions and rights have a check of their own.
   - **For backup sets only,** not for a copy of a whole PostgreSQL server.
   - **Write down the oid of the restored and of the old database:**
     `sudo -u postgres psql -p <cluster port> -Atc "SELECT oid, datname FROM pg_database ORDER BY datname"`. Both have the same
     tables, and renaming swaps their names, but an oid never changes: it is how the later steps prove which one they used.
   - **Do not switch to it yet:** `HYPERCHAT_DB_NAME` and the databases' names stay as they are until step 5 says so. An API
     started by mistake then asks for the old database, which is closed, not for the restored sessions.
   - **That is not harmless either:** if the old database was open to it, such an API took sign-ins, donations and provider
     notifications into the old, damaged database, the providers count them as delivered, and the switch discards them. If a proof shows that it ran: stop it,
     write down from when to when, and keep the old database until all of this is done:
     - list the payments, refunds and disputes of that time from Razorpay's and Stripe's own records, and the identity checks
       from Didit's. For a donation that is also in the restored database, follow `docs/payments-api.md` (sections 6 and
       6a) once the API is up. A donation begun in that time is **not** in it: sending its notification again only gives
       `unknown_order`. Give the owner those payments with what the old database says about them; the owner decides each;
     - read in the old database, changing nothing, what else was made in that time (sign-ups, passwords, settings), and give
       the owner the list: it is lost unless it is entered again.
4. **Witness:**
   - `witness select` over the live file and every copy.
   - Keep the newest; never replace the live file with an older one.
5. **Reconcile external state:** Razorpay and Stripe payments after the set's time, those an API started by mistake took
   included (step 3), KYC changes (above).
   - **Sessions [APPROVAL]:** before any service starts, end every restored session, the agency owners' too, then
     prove it:
     `bash <checkout>/deploy/tools/restore-services.sh <dev|prod> check && sudo -u postgres <release>/venv/bin/python -B -m app.backup.sessions --dsn "port=<cluster port> dbname=<restored database>" --confirm-database <restored database>`
     (from `<release>/backend`). **The restore is not finished until it exits 0** (both counts under `"still_open"` are
     0). Exit 2 is never a pass. `refused`: nothing was changed, and the message names what is in the way. `not completed`: the
     connection or the server failed, and a part may already be ended; run it again. It refuses a database
     that is closed or does not belong to the environment, and it refuses while another database of the environment is open or
     in use ("Which databases belong to the environment", above). It also refuses without `public.agency_sessions`: add `--set-before-0063` only if
     the set's manifest names a migration older than 0063 (from 0063 on the step refuses the flag). Ending `public.sessions` alone is not enough: agency owners
     sign in through `public.agency_sessions`.
     **Which database was it?** Exit 0 on another database proves nothing, and `--confirm-database` only repeats `--dsn`.
     The output's `"database"` must show the oid written down for the restored database, and the set's migration.
     **Run it again with `--check-only`, behind the same check, just before the API starts, on the database the API will open:** take the name and
     the port from `HYPERCHAT_DB_NAME` and `HYPERCHAT_DB_PORT` in the environment's `api.env`, not from this page or from memory.
     It must exit 0 and show the same oid. If the oid is another one, start nothing: the API would open the wrong database.
     The set's session rows are as they were at its time, so a session revoked after it (logout, password reset,
     admin revoke, deactivation) is live again otherwise. Rotating `HYPERCHAT_AUTH_SECRET` does **not** end sessions:
     sessions are found by the hash of their token, and the secret only signs CSRF tokens and the OAuth state.
   - **OBS links [APPROVAL]:** before the API starts, end every restored OBS link, then prove it (owner decision
     2026-12-16: a restore never reactivates a revoked link):
     `bash <checkout>/deploy/tools/restore-services.sh <dev|prod> check && sudo -u postgres <release>/venv/bin/python -B -m app.backup.obs_links --dsn "port=<cluster port> dbname=<restored database>" --confirm-database <restored database>`
     (from `<release>/backend`). **The restore is not finished until it exits 0** (`"still_usable": 0`); run it again
     with `--check-only` just before the API starts. It refuses as the sessions step does, and both times
     its `"database"` must show the same oid as the sessions step or check just before it. Creators then make new links. From 0121 on its answer also says
     `"reveal_verified": true`: until the step has recorded that, the API shows no OBS link (Q-126 R3).
   - **Emailed links [APPROVAL]:** before any service starts, end every open password reset link, invitation and confirmation
     link, then prove it:
     `bash <checkout>/deploy/tools/restore-services.sh <dev|prod> check && sudo -u postgres <release>/venv/bin/python -B -m app.backup.links --dsn "port=<cluster port> dbname=<restored database>" --confirm-database <restored database>`
     (from `<release>/backend`). No service starts before it has exited 0 (every count under `"still_open"` is 0), and again
     with `--check-only` just before the API starts. It refuses as the sessions step does and shows the same oid. Tables that
     the set is too old for are named under `"absent"`. It sends no email: invite again whoever still needs it.
     **Partner keys:** it ends only the keys that are named, each with `--partner-key <id>`, both times; ids are in the rights list
     below. Name each key that works again but was revoked after the set. The answer's `"partner_keys"` must show
     `"still_working": 0`; account for every key under `"working_not_named"`.
   - **Rights, compared:** `umask 077; sudo -u postgres <release>/venv/bin/python -B -m app.backup.rights --dsn "port=<cluster port> dbname=<database>" --confirm-database <database> > <private folder>/hyperchat-rights-<before|after>.json`
     (as root, from `<release>/backend`) only reads. It lists accounts and roles, linked Google sign-ins, passkeys, partner keys with
     the partner's short name, creators' owners, approval settings, moderators, blocked donors, identity decisions, agencies, their
     owners and partnerships, one row per line, by id. It does not show changed email addresses or passwords; the table above covers
     those. From migration 0046 on.
     **When:** before planned work, on the running database, **before** the work begins; without that file there is nothing to
     compare with. Again on the restored database; then `diff` the two and explain every line except `"database"`.
     **Keeping it:** the files are personal data (roles, blocks and identity decisions by id). Only root may read them (mode
     0600). If the server itself may be lost, keep one copy on the owner's own encrypted disk. Never in a chat, a ticket, the
     repository or CI. Delete every copy, and the `diff`, when every line is explained and the owner has accepted the result, at the
     latest 30 days after the work.
   - **Switch to the restored database [APPROVAL]**, only now that all three steps have exited 0 on it, by renaming, never by
     another `HYPERCHAT_DB_NAME`: the nightly backup accepts only the environment's own database name, and every service's
     environment file names it. With nobody connected to either:
     `bash <checkout>/deploy/tools/restore-services.sh <dev|prod> check && sudo -u postgres psql -X -p <cluster port> -d postgres -v ON_ERROR_STOP=1 -c 'ALTER DATABASE "<old database>" RENAME TO "<old database>_before_restore"' -c 'ALTER DATABASE "<restored database>" RENAME TO "<old database>"'`.
     Then the query of "Which databases belong to the environment" must show the restored oid under the environment's name and
     open, and the old oid under the new name and closed. If only the first rename was done, no service can start: run the second one alone.
     **Back again:** "Going back", below.
     The old database stays closed until the owner lets it be deleted; its closing moves with the rename.
   - **Authority [APPROVAL]:** the mandatory re-apply step ("After every whole-database restore", above).
   - **Transcription [APPROVAL]:** "Transcription after a restore", above.
   - **Payouts [APPROVAL]:** "Payout confirmation after a restore", above; they stay closed until then.
6. **Start the services [APPROVAL]**, only after the sessions step, the OBS links step **and** the emailed links step have exited 0, all three
   once more with `--check-only`, with the name and port in `api.env`; the sessions check shows the restored database's oid:
   `bash <checkout>/deploy/tools/restore-services.sh <dev|prod> start <that oid>`.
   - **What it does:** first it makes sure that this oid is the right one by its own record (after a restore: the one that `restore` made; without one: the one in use at
     the first stop), that every unit it may start names it and every other installed service too, that it has the environment's own name, that no other database of the environment is open, and that the three steps still
     pass with `--check-only`. The rest runs as a systemd service of its own, `hyperchat-restore-start-<dev|prod>`. It starts the
     verifier first, then the API, asks the API whether its database answers, and looks in PostgreSQL whether the services are connected to
     that oid and to no other. Only then does it enable them. It starts and enables no unit that is not on the list of the first stop.
   - Only exit 0 with `STARTED` counts. If anything fails or interrupts it, it locks and stops everything again (`NOT STARTED`): find
     the cause, then run `start` again. If it was killed, systemd does the same. If the server went down meanwhile, `check` says that a start
     ended before it was complete: run `stop`, then `start`.
   - **`--code <folder>`** at the end of `look`, `stop` and `start`: the folder with `backend/` and `venv/` for the three steps, if `postgres`
     cannot read the checkout or the running release. Everybody may read it and only root may change it, or a folder above it.
   - **The others:** start the units it lists as still down, one at a time and in its order: the worker, then cleanup, then the others.
     **Hold media deletion first:** set `HYPERCHAT_MEDIA_CLEANUP_HOLD=true` in the environment's `api.env` before the cleanup timer can run: a restored database may not name files that exist in the bucket, and media has no backup. Clear it only after the data is checked.
   - **Finish:** run the same `start` again. It changes no unit, verifies the same things once more and says `COMPLETE` when every
     unit of the list is enabled again. Until then the list is kept.
7. **Check:** `/health`, `check_isolation.sh` (it looks at the right to connect, not at the closing: its line about the kept
   old database is expected until that is deleted, any other line is not), the KYC admin view `witness.problem`, a test donation path (DEV first).

### Going back to the database that was in use
Each of the two commands needs the owner's approval, each time **[APPROVAL]**. Both want everything stopped and locked, and change only
the script's record: the databases are closed, opened and renamed by hand, as in "Database corruption", steps 1 and 5.

| Command (`bash <checkout>/deploy/tools/restore-services.sh <dev\|prod> ...`) | When | Before it |
|---|---|---|
| `give-up` | a restore has begun, and the services have never opened the restored database | close the restored database |
| `original <oid>`, and the approval names this oid | `stop` could not tell which database was in use; or the services have already opened the restored one | close every other database of the environment |

- **After `give-up`** open the old database under its own name, then `start` with its oid. The restored one stays closed until it is deleted.
- **After `original`** a person has decided, not the record. So the three steps (sessions, OBS links, emailed links) are run on that database as after a
  restore, and `start` demands them: everybody signs in again and creators make new OBS links.
- **If the restored database was already open,** going back loses what came in since then. The command says since when. Before the approval, give the owner:
  - what is only in the restored database since that time, counted there by hand: donations, refunds, sign-ups, payouts and ledger entries;
  - the payments, refunds and disputes since the time of the set from Razorpay's and Stripe's own records, compared with both databases. The owner decides each one that is missing.
- **A new server** has nothing to go back to: both commands refuse.

### Stopping and starting without the script (fallback)
Only to **stop, lock and check**, with the same list, lock and checks as `deploy/tools/restore-services.sh`. **Never restore or start by hand:** only the
script knows which database is the right one. If it does not work, repair it first; everything stays down until then.

- **First try to bring the script:** it needs the checkout of the deployed commit that it comes from (`deploy/` and `backend/`), in a folder that only root can write.
- Only if that is not possible: paste the block below into **one root shell** (bash) and keep that shell open. It only defines
  names and functions and prints the installed units; it changes nothing. If an installed unit is not printed (masked or broken), stop and ask. For DEV change its first line. `set -x` shows every command.
- It uses the script's own files, so the script can take over at any point, and the other way round.

| Instead of | Type | Go on only if it prints |
|---|---|---|
| `restore-services.sh <dev\|prod> stop` | `stop_all; check` | `LOCKED` |
| `restore-services.sh <dev\|prod> check && <command>` | `check && <command>` | `LOCKED`, and then the command's own result |

**When the script is there, run its `stop` once more, before anything is restored:** it keeps all this and writes down which databases exist. In a new shell paste the block again; the files keep what was done.

```bash
U=hyperchat-prod; S=prod; PORT=8001   # DEV: U=hyperchat; S=dev; PORT=8000
R=/var/lib/hyperchat-restore; E=/etc/systemd/system; A=AssertPathExists=/nonexistent/database-restore
C=ExecCondition=/bin/false            # for services only
ALL=$(for n in api.socket api.service stepup.socket stepup.service worker.service cleanup.timer cleanup.service alert-delivery.service \
  paymonitor.timer paymonitor.service paymonitor-stripe.timer paymonitor-stripe.service rates.timer rates.service \
  invscan.timer invscan.service ledger-poster.timer ledger-poster.service settlement-sync.timer settlement-sync.service;
  do [ "$(systemctl show -p LoadState --value $U-$n)" != loaded ] || echo $U-$n; done); echo "$ALL"
API=$(grep -- '-api\.' <<<"$ALL")
on_disk() {   # what stop_all changed: the lock files, the links that enabled a unit (*.wants), the list
  f=$(find $E -maxdepth 1 -type d) || return 1; for n in $ALL; do f="$f $E/$n.d/zz-restore-lock.conf"; done
  [ ! -e $R/$S.enabled ] || f="$f $R/$S.enabled $R ${R%/*}"; sync $f && sync -d $f
}

stop_all() { (
  trap '' INT TERM HUP PIPE         # complete it
  install -d -m 700 $R
  if [ ! -e $R/$S.enabled ]; then   # written once, before anything changes
    for u in $ALL; do case "$(systemctl is-enabled $u)" in
      enabled) echo "enabled $u" ;; disabled | static) ;; *) echo "UNKNOWN $u" ;; esac; done > $R/$S.new
    grep UNKNOWN $R/$S.new || ln $R/$S.new $R/$S.enabled; rm -f $R/$S.new
  fi
  rm -f $R/$S.stopped               # back only when all this is on disk
  for u in $ALL; do
    install -d -m 755 $E/$u.d
    { printf '[Unit]\n%s\n' $A; case $u in *.service) printf '[Service]\n%s\nRestart=no\nSuccessExitStatus=\n' $C ;; esac; } > $E/$u.d/zz-restore-lock.conf
  done
  systemctl daemon-reload; systemctl stop $ALL
  if [ -e $R/$S.enabled ]; then cat $R/$S.enabled; systemctl disable $ALL; else echo 'NO LIST: not disabled'; fi
  on_disk || { echo 'NOT ON DISK: run stop_all again'; exit 1; }
  sleep 1; echo "stopped $(date +%s)" > $R/$S.stopped
  for u in $ALL; do [ "$(systemctl is-active $u)" != failed ] || echo "failed $u" >> $R/$S.stopped; done
); }

check() { (
  bad=0; no() { echo "FAIL $*"; bad=1; }
  for u in $ALL; do
    c=$(systemctl cat $u) || no "$u cannot be read"
    grep -A 2 -xF "# $E/$u.d/zz-restore-lock.conf" <<<"$c" | grep -xF $A > /dev/null || no "$u is not locked"
    ! grep -E '^(Assert[A-Za-z]*|ExecCondition)=[[:space:]]*$' <<<"$c" || no "$u clears the lock"
    case $u in *.service) c=$(systemctl show -p ExecCondition -p SuccessExitStatus -p Restart $u)
      grep -xF Restart=no <<<"$c" > /dev/null || no "$u would restart by itself"
      grep '^SuccessExitStatus=' <<<"$c" | grep -vE '[= ]1( |$)' > /dev/null || no "$u counts exit code 1 as a success"
      grep -F "{ path=${C#*=} ; argv[]=${C#*=} ; ignore_errors=no ;" <<<"$c" > /dev/null || no "$u is not locked" ;; esac
    [ "$(systemctl show -p NeedDaemonReload --value $u)" = no ] || no "$u needs a daemon-reload"
    a=$(systemctl is-active $u)
    [ "$a" = inactive ] || { [ "$a" = failed ] && grep -xF "failed $u" $R/$S.stopped; } || no "$u is $a"
    case "$(systemctl is-enabled $u)" in disabled | static) ;; *) no "$u is not disabled" ;; esac
  done
  case "$API" in *.socket*) l=$(ss -xlH) || no 'ss'; l=$(grep -F /run/$U-api.sock <<<"$l") ;;
    *) l=$(ss -Hltn "sport = :$PORT") || no 'ss' ;; esac
  [ -z "$l" ] || no "the API's listener is open: $l"
  [ -e $R/$S.enabled ] || no 'no list of the enabled units'
  t=$(sed -n 's/^stopped //p' $R/$S.stopped); o=$(journalctl -q -o short-unix | head -n 1)
  [ "${o%%.*}" -lt "$t" ] || no 'the journal does not reach back to the stop'
  j=$(journalctl -q -o cat -u $U-api.service -u $U-api.socket --since "@$t") || no 'the journal cannot be read'
  ! grep -E '^(Starting|Started|Listening on) ' <<<"$j" || no 'the API was started after the stop'
  [ $bad = 0 ] && echo LOCKED
); }
```

### VPS failure / restoration to a new VPS
1. **Provision [APPROVAL]:**
   - A new Ubuntu VPS, PostgreSQL 17 clusters (production and DEV; PostgreSQL 17 is the only application version).
   - `deploy/postgres/setup_cluster.sh` **without a database name** (step 5 makes the database), `roles.sql`, pg_hba / pg_ident (`deploy/README.md`).
   - **With more than one cluster on the server** put the environment's `api.env` with its four `HYPERCHAT_DB_` lines in place before the stop
     of step 2: the script reads the port there. With one cluster it finds the port by itself.
   - OS users `hyperchat`, `hyperchat-prod`, `hyperchat-[prod-]stepup`.
2. **Releases:** deploy the same commit the old server ran; never an unreviewed one. The API's socket, the API, the
   worker and the cleanup timer are installed but not started before step 9.
   - **Leave out these commands of `deploy/README.md`**, and the checks there that need a running API, until step 9:
     - DEV, "Deploy a commit", step 5: `systemctl restart hyperchat-api`, `systemctl enable --now hyperchat-worker` and
       `systemctl restart hyperchat-worker`; and later `systemctl enable --now hyperchat-cleanup.timer`;
     - production, step 10: `systemctl enable --now hyperchat-prod-api.socket hyperchat-prod-api hyperchat-prod-cleanup.timer`;
       the `systemctl daemon-reload` before it is still needed;
     - production worker, step 5: `systemctl enable --now hyperchat-prod-worker`.
   - **Enable, then stop and lock at once,** as soon as the unit files are installed and before any data is there. Name the units
     that this environment shall run; without `--now` none of them starts:
     `systemctl enable hyperchat[-prod]-api.socket hyperchat[-prod]-api.service hyperchat[-prod]-stepup.socket hyperchat[-prod]-stepup.service hyperchat[-prod]-worker.service hyperchat[-prod]-cleanup.timer <the others> && bash <checkout>/deploy/tools/restore-services.sh <dev|prod> stop`.
     The stop writes these units down and disables them again: this list is what step 9 may start. Read it in the output. The same `check`
     stands in front of every restore command here too.
   - **Proof for a new server:** right after the lock, and just before the restore (step 5), run the check, and
     `journalctl -u hyperchat[-prod]-api.service` **without** `--since`: it prints `-- No entries --`, because here the API has never
     run. If it shows anything, the API was started: tell the owner before going on.
3. **Fetch the newest off-site set [APPROVAL]:**
   - **First, the allowed-signers file:** put the environment's allowed-signers line **from the owner's own records** into `/etc/hyperchat-backup/offsite-sign-<env>.allowed` (root, 0644). Never take it from the bucket, a backup or the lost server.
   - `offsite list` / `verify`: only sets signed by that key are listed; anything else is under `refused`.
     - Choose the newest set whose `uploaded_at` is before any suspected compromise of the old server.
     - An unexpected refused set (planted, unsigned, future-stamped) is a security event: report it before going on.
   - `offsite fetch` the chosen set. It keeps `COMPLETE.json` and `COMPLETE.json.sig`.
   - **Where the files are decrypted (the owner's PC), check the signature again:**
     `cmd /c "ssh-keygen -Y verify -f allowed -I hyperchat-offsite-<env> -n hyperchat-offsite -s COMPLETE.json.sig < COMPLETE.json"` must print `Good "hyperchat-offsite" signature…`.
   - Decrypt them **offline with the owner's private key**.
   - Check each file against the signed `COMPLETE.json` (`plain_sha256`) and the set's manifest.
4. **Verify:** `restore_check --scratch` on the decrypted set.
5. **Restore [APPROVAL]:** into the empty cluster, with the command of "Database corruption" step 3 and the environment's own database name; write down its oid as there.
   There is no old database and so no later switch: only step 2 (nothing started before step 9, and the lock)
   keeps the restored sessions out of reach.
6. **Witness:**
   - `witness select` over every surviving copy, from all off-site sets of this environment.
   - Install the newest as `/var/lib/hyperchat-kyc/<env>.witness`, owned by the service user, mode 0600, then `chattr +a`.
   - It will normally match the restored set or be newer. Then follow the KYC table above.
7. **Credentials [APPROVAL]:** re-create `api.env` and `stepup.env` from the owner's records. Generate a new `HYPERCHAT_AUTH_SECRET`
   (this ends in-flight Google sign-ins and the CSRF tokens clients hold, not sessions).
   - **Sessions [APPROVAL]:** before any service starts, end every restored session, the agency owners' too, then
     prove it:
     `bash <checkout>/deploy/tools/restore-services.sh <dev|prod> check && sudo -u postgres <release>/venv/bin/python -B -m app.backup.sessions --dsn "port=<cluster port> dbname=<restored database>" --confirm-database <restored database>`
     (from `<release>/backend`). **The restore is not finished until it exits 0** (both counts under `"still_open"` are
     0). Exit 2 is never a pass. `refused`: nothing was changed, and the message names what is in the way. `not completed`: the
     connection or the server failed, and a part may already be ended; run it again. It refuses a database
     that is closed or does not belong to the environment, and it refuses while another database of the environment is open or
     in use ("Which databases belong to the environment", above). It also refuses without `public.agency_sessions`: add `--set-before-0063` only if
     the set's manifest names a migration older than 0063 (from 0063 on the step refuses the flag). Ending `public.sessions` alone is not enough: agency owners
     sign in through `public.agency_sessions`.
     **Which database was it?** Exit 0 on another database proves nothing, and `--confirm-database` only repeats `--dsn`.
     The output's `"database"` must show the oid written down for the restored database, and the set's migration.
     **Run it again with `--check-only`, behind the same check, just before the API starts, on the database the API will open:** take the name and
     the port from `HYPERCHAT_DB_NAME` and `HYPERCHAT_DB_PORT` in the environment's `api.env`, not from this page or from memory.
     It must exit 0 and show the same oid. If the oid is another one, start nothing: the API would open the wrong database.
     The set's session rows are as they were at its time, so a session revoked after it (logout, password reset,
     admin revoke, deactivation) is live again otherwise. Rotating `HYPERCHAT_AUTH_SECRET` does **not** end sessions:
     sessions are found by the hash of their token, and the secret only signs CSRF tokens and the OAuth state.
   - **OBS links [APPROVAL]:** before the API starts, end every restored OBS link, then prove it (owner decision
     2026-12-16: a restore never reactivates a revoked link):
     `bash <checkout>/deploy/tools/restore-services.sh <dev|prod> check && sudo -u postgres <release>/venv/bin/python -B -m app.backup.obs_links --dsn "port=<cluster port> dbname=<restored database>" --confirm-database <restored database>`
     (from `<release>/backend`). **The restore is not finished until it exits 0** (`"still_usable": 0`); run it again
     with `--check-only` just before the API starts. It refuses as the sessions step does, and both times
     its `"database"` must show the same oid as the sessions step or check just before it. Creators then make new links. From 0121 on its answer also says
     `"reveal_verified": true`: until the step has recorded that, the API shows no OBS link (Q-126 R3).
   - **Emailed links [APPROVAL]:** before any service starts, end every open password reset link, invitation and confirmation
     link, then prove it:
     `bash <checkout>/deploy/tools/restore-services.sh <dev|prod> check && sudo -u postgres <release>/venv/bin/python -B -m app.backup.links --dsn "port=<cluster port> dbname=<restored database>" --confirm-database <restored database>`
     (from `<release>/backend`). No service starts before it has exited 0 (every count under `"still_open"` is 0), and again
     with `--check-only` just before the API starts. It refuses as the sessions step does and shows the same oid. Tables that
     the set is too old for are named under `"absent"`. It sends no email: invite again whoever still needs it.
     **Partner keys:** it ends only the keys that are named, each with `--partner-key <id>`, both times; ids are in the rights list
     below. Name each key that works again but was revoked after the set. The answer's `"partner_keys"` must show
     `"still_working": 0`; account for every key under `"working_not_named"`.
   - **Rights, compared:** `umask 077; sudo -u postgres <release>/venv/bin/python -B -m app.backup.rights --dsn "port=<cluster port> dbname=<database>" --confirm-database <database> > <private folder>/hyperchat-rights-<before|after>.json`
     (as root, from `<release>/backend`) only reads. It lists accounts and roles, linked Google sign-ins, passkeys, partner keys with
     the partner's short name, creators' owners, approval settings, moderators, blocked donors, identity decisions, agencies, their
     owners and partnerships, one row per line, by id. It does not show changed email addresses or passwords; the table above covers
     those. From migration 0046 on.
     **When:** before planned work, on the running database, **before** the work begins; without that file there is nothing to
     compare with. Again on the restored database; then `diff` the two and explain every line except `"database"`.
     **Keeping it:** the files are personal data (roles, blocks and identity decisions by id). Only root may read them (mode
     0600). If the server itself may be lost, keep one copy on the owner's own encrypted disk. Never in a chat, a ticket, the
     repository or CI. Delete every copy, and the `diff`, when every line is explained and the owner has accepted the result, at the
     latest 30 days after the work.
   - **Authority [APPROVAL]:** the mandatory re-apply step ("After every whole-database restore", above).
   - **Transcription [APPROVAL]:** "Transcription after a restore", above. Leave `HYPERCHAT_SARVAM_API_KEY` out of the new `api.env` until its last step.
8. **DNS:** TLS (certbot), DNS to the new IP.
9. **Services [APPROVAL]**, only after the sessions step, the OBS links step **and** the emailed links step have exited 0, all three once more with `--check-only` as they
   say: `bash <checkout>/deploy/tools/restore-services.sh <dev|prod> start <the restored database's oid>`, as in "Database corruption", step 6, with everything it says there: the
   verifier first, then the API, then the units it lists (hold media deletion first: "Service recovery order", step 5), then the same `start` again.
   The backup timers after that.
10. **Checks:** `check_isolation.sh`, smoke tests (`deploy/README.md`).
11. **Reconcile:** Razorpay and Didit.

### Lost storage credentials
- **Upload token lost or leaked:** revoke it in the provider console **[APPROVAL]** and issue a new backup-only token.
  - Existing objects stay protected by object lock.
  - Objects the token holder **added** are possible (the lock does not stop new keys). They are refused unless signed: run `offsite list` and report anything under `refused`.
- **Signing key exposed (server compromised):**
  1. Create a new signing key on the rebuilt or cleaned server, and record its line.
  2. Keep the old line in the owner's records, marked with the compromise time.
  3. Old sets still verify with the old line. Trust only those whose `uploaded_at` is before the compromise.
  
  Do not use `valid-before` in the file for this: ssh-keygen checks it against the current time, so old sets would stop verifying.
- **GPG private key lost:** the off-site copies are unreadable. Create a new key pair, switch the recipient file, and take a fresh set at once. Local sets remain plaintext on the server.

### Accidental deletion
- **Rows deleted in the application:** restore a set into a scratch / disposable database (`restore_check --server`, read-only use). Copy back only the needed rows by hand **[APPROVAL]**, through the owner role, with the guards in mind. Never overwrite the live database to recover single rows.
- **A local set deleted:** the off-site copy (if enabled) or the next set.
- **Off-site objects:** protected by object lock for the retention period (owner configuration).

### Failed migration
1. Migrations run in one transaction where possible. A failure leaves the previous head: check `alembic current`.
2. Take a backup **before** every deploy (`deploy/README.md`).
3. If a migration completed but the release must go back:
   - code rollback first;
   - `alembic downgrade` only by explicit decision (several downgrades refuse once data depends on them, e.g. 0023 after enforcement left draft);
   - otherwise restore the pre-deploy set **[APPROVAL]**, with the API and its socket down and locked as in "Database corruption"
     steps 1 and 6, into a new database that is switched to only after all three steps have exited 0 (steps 3 and 5 there: the sessions
     step, the OBS links step and the emailed links step), and handle the witness, the sessions step, the authority step and reconciliation as above, and transcription.

### KYC witness mismatch
`kyc_enforcement_witness_mismatch` (critical) or `witness.problem` in the admin view:
1. Do not acknowledge blindly.
2. Find out why: a restore, a wrong database (`HYPERCHAT_DB_NAME`), a replaced or missing file, or the other environment's file.
3. Follow the generation table above and `docs/kyc-rollout.md` "After a restore".

### Service recovery order
1. PostgreSQL.
2. Verifier socket (`hyperchat[-prod]-stepup.socket`; admins need it only once MFA is active).
3. API: `hyperchat[-prod]-api.socket` and its service. After a restore only once the sessions and OBS links steps have
   exited 0.
4. Worker: realtime events older than 10 minutes expire, see `deploy/README.md`.
5. Cleanup timer. **Hold media deletion first:** set `HYPERCHAT_MEDIA_CLEANUP_HOLD=true` in the environment's `api.env` before the cleanup timer can run after any restore or rebuild (`docs/uploads-api.md`).
6. Backup and off-site timers.

Stop order is the reverse. The worker can stop at any time. Stop the API together with its socket: the service alone is
started again by the next request.

## Installation (later; each step [APPROVAL])
- **Script:** `install -o root -g root -m 750 deploy/backup/hyperchat-pgbackup.sh /usr/local/sbin/hyperchat-pgbackup`. The same script serves both environments.
- **Units:** production: `install -o root -g root -m 644 deploy/backup/hyperchat-pgbackup.{service,timer} /etc/systemd/system/`.
  DEV: the unit carries no cluster dependency; exactly one cluster drop-in supplies it, and the unit refuses to start without
  one (`AssertPathExistsGlob`). Install them in **one** step, with `<cluster>` = `15-restoretest` (shared VPS) or
  `17-hyperchat_dev` (DEV's own host): `install -o root -g root -m 644 deploy/backup/hyperchat-dev-pgbackup.{service,timer} /etc/systemd/system/ && install -d -o root -g root -m 755 /etc/systemd/system/hyperchat-dev-pgbackup.service.d && install -o root -g root -m 644 deploy/backup/hyperchat-dev-pgbackup.service.d/cluster-<cluster>.conf /etc/systemd/system/hyperchat-dev-pgbackup.service.d/`.
  Never both drop-ins on one host. Then `systemctl daemon-reload`; `systemctl show -p Requires hyperchat-dev-pgbackup.service`
  must name the host's cluster. The S0-6 backup monitor (installed on DEV's host, not in this repository) pins the unit's hash: re-pin it in the same window.
- **Sandbox (audit S7):** both backup units carry `NoNewPrivileges`, `ProtectSystem=strict` with `ReadWritePaths` for the environment's own backup directory only, `PrivateTmp` and `ProtectHome`.
  - **The backup script runs the PostgreSQL tools through `runuser -u postgres --`, never `sudo`.**
    - The host's sudo is sudo-rs, which refuses to run at all under `NoNewPrivileges`. The transient-unit probe of 2026-11-28 showed it on both clusters, with the message "the no new privileges flag is set, which prevents sudo from running as root".
    - `runuser` only drops privileges, so it works in the sandbox. It needs root, and the script refuses anything else.
    - The installed copies (`/usr/local/sbin/hyperchat-pgbackup` and DEV's `-dev` copy) must be this version before their units get the sandbox.
  - Then one manual run per unit must end `backup ok`.
  - **DEV:** the S0-6 backup monitor pins the DEV unit's hash, so the unit and a re-pinned monitor go in together, between two monitor runs.
- **Production:** keeps its existing timer. A manual run (`systemctl start hyperchat-pgbackup.service`) must end `backup ok`. Existing old-layout dumps stay until 3 new sets exist.
- **DEV:** `systemctl enable --now hyperchat-dev-pgbackup.timer`.
- **Then:** `restore_check --scratch` on the first set of each environment, and record the JSON result.
