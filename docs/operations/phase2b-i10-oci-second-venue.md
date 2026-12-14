# Phase 2B I10 — venue C runbook (disposable OCI VM)

**Status: prepared, NOT run.** This step provisions a billable OCI resource. It needs its own owner
approval first. On 2026-12-14 the owner made OCI the independent second venue. That decision is a narrow
exception to the PAY-15 OCI-only rule and changes nothing else.

Venue A is the GitHub-hosted runner (job `phase2b-pg17`, the primary venue). Venue B is the derivation
from migration source (`database/phase2b/derive_i10.py`). Venue C repeats venue A's run on a machine
that has nothing in common with GitHub's infrastructure. The baseline counts as reproduced only when A = B = C.

## What must be identical to venue A

| Item | Value |
|------|-------|
| Repository commit | the 40-hex commit of the green `phase2b-pg17` run named in `docs/operations/phase2b-i10-pg17.md` |
| PostgreSQL | PGDG `postgresql-17` / `postgresql-client-17` = `17.12-1.pgdg24.04+1` (server reports 17.12) |
| OS | Ubuntu 24.04 (the PGDG build above is for noble) |
| Bootstrap | `deploy/postgres/roles.sql`, then the three `CREATE/REVOKE/GRANT ... DATABASE` statements from `deploy/postgres/setup_cluster.sh`, then migrations 0001 → each head run as `hyperchat_migrator` |
| Cluster | `initdb --encoding=UTF8 --locale=C.UTF-8 --data-checksums`, loopback 127.0.0.1:55447 (E17), X17 on 55457 |
| Script | `database/phase2b/reference_run.sh` (the same file venue A runs; `oci_second_venue.sh` only prepares the VM) |

The `environment.json` file of each venue records the sha256 of every bootstrap and script input.
Compare those values before comparing any catalog data.

## Rules

- Use a fresh VM. It must hold no HyperChat data, no credentials, no provider keys, no SSH keys to DEV or
  production, and no route to those hosts. Never use the DEV VM (130.210.110.106). Never use any existing instance.
- Use the smallest shape that runs Ubuntu 24.04. About 2 GB of RAM is enough.
- The VM is destroyed (terminated, with its boot volume) as soon as the tarball has been copied off.

## Steps

1. **Owner go.** Record who approved the step and when. Without this go, nothing is provisioned.
2. Provision an Ubuntu 24.04 instance in the owner's tenancy, then SSH to it as the default user.
3. Copy the script from the pinned commit itself, not from a local checkout:
   ```
   curl -fsSLo oci_second_venue.sh https://raw.githubusercontent.com/Ankit-KK/hyperchat-v2/<COMMIT>/database/phase2b/oci_second_venue.sh
   sudo PHASE2B_COMMIT=<COMMIT> bash oci_second_venue.sh
   ```
   The script refuses to run on a VM that already has PostgreSQL. It clones and checks out the exact commit,
   installs PGDG 17.12 and runs `reference_run.sh` as an unprivileged user. It then writes
   `/root/phase2b-venue-c-<COMMIT>.tar.gz` and prints that file's sha256.
4. Copy the tarball off the VM and check its sha256 against the printed value.
5. Compare venue C with venue A. Download the `phase2b-i10-pg17-<COMMIT>` CI artefact, then run:
   - `sha256sum -c SHA256SUMS` inside each artefact directory;
   - `diff` the per-head `captures/<head>.json`, `captures/<head>.cat.json` and `captures/<head>.verify.json` files between A and C. They must be byte-identical.
     Only `environment.json` and the `junit-*.xml` timings may differ;
   - check that C's `compare-report.json` has an empty `problems` list (and the script exited 0).
6. **Terminate the instance** and delete its boot volume. Record the instance OCID, the terminate time and
   the tarball sha256 in the evidence doc, under "Venue C".
7. If A ≠ C, do not change any pin. Record the difference in the evidence doc and report it to the coordinator.
