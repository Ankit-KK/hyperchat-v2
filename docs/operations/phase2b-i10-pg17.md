# Phase 2B — the verifier's I10 baseline on PostgreSQL 17 (evidence)

**Status: Phase 2B is OPEN.** A = B holds on the primary venue at all 65 heads (0034 → 0098). Venue C, the
independent second capture, is prepared and has not been run. The owner ruled on 2026-12-14: *"keep the verifier's
baseline_unverified status until both independent reference captures agree. GitHub CI alone is not sufficient to close
Phase 2B."* So `I10_BASELINE_CONFIRMED` stays `False`, both component lists are unchanged, and every database still
reports I10 `baseline_unverified`. `backend/app/payments/verify.py` is not modified by this work.

| Venue | What | State |
|-------|------|-------|
| A | GitHub-hosted runner, CI job `phase2b-pg17` (primary) | captured, 65 heads |
| B | the derivation from migration source and `roles.sql` (`database/phase2b/derive_i10.py`), committed before any capture code (ea1d9526) | derived, 65 heads |
| C | a disposable OCI VM ([runbook](phase2b-i10-oci-second-venue.md), `database/phase2b/oci_second_venue.sh`) | **not run**: needs its own owner approval (billable) |

## Result on venue A (run 49297728056, head a8fa664e, main 83386f7a merged)

- **A = B.** `compare_i10.py` reports 65 heads compared and 0 problems, key for key: functions (identity args,
  return type, SETOF, language, volatility, strictness, SECURITY DEFINER, leakproof, parallel, proconfig, owner, prosrc
  md5, ACL), relations (kind, owner, table ACL, column ACL), triggers (function, tgtype, enabled, args,
  deferrable / initdeferred / constraint, WHEN, update columns), schema public (owner, ACL), the migrator → owner edge
  (admin / inherit / set) and the database owner.
- **The verifier at every head.** It ran as `hyperchat_readonly` and reported exactly one I10 problem,
  `baseline_unverified`, with no other finding on any of the 65 pristine databases.
- **The activation tests in Phase 2B mode.**
  - E17 (127.0.0.1:55447): `test_i10_act_pristine*`, `test_i10_act_changed*` and `test_rev7_c0_db` ran 43 tests,
    with 0 failures, 0 errors and 0 skips.
  - X17 (exclusive cluster, 127.0.0.1:55457): `test_i10_act_migrator_edge_*` (A2 / I9) ran 3 tests, with 0 failures,
    0 errors and 0 skips.
  - A skip fails the run (`junit_check.py`). The quarantine directory stayed empty.
- **Reproducibility.** During development, a local run against the Docker Official Image `postgres:17.12` (a Debian
  build, not the PGDG noble build, and not evidence) produced all 192 capture files (`<head>.json`, `.cat.json`,
  `.verify.json`) of heads 0034–0097 byte-identical to venue A's (run 49288075446). Run 49297728056 reproduced
  the committed venue-A manifest at every one of those 64 heads (`manifest.py --check`).

## Discrepancies and their resolution

Every difference between B and A was investigated before any value changed. None was resolved by copying an observed
value.

| # | Where | Derived (B) | Captured (A) | Cause | Resolution |
|---|-------|-------------|--------------|-------|------------|
| D1 | `ledger_payout_walk_candidates` return type, heads 0090–0097 (8 leaves) | `record` | `uuid` | **Derivation model error.** CREATE FUNCTION treats `RETURNS TABLE` columns as OUT parameters. With exactly one output column the result type is that column's type (still SETOF). Migration 0090 declares `RETURNS TABLE (o_streamer_id uuid)`. Rule R9 sent every `RETURNS TABLE` to `record`. | Commit 64417d90 fixes R9: one TABLE column gives its own type, more than one give `record`, the same rule as for OUT arguments. The verifier's `FN_EXPECT` pin was already `uuid`. The derivation sha256 changed from `365dcec8…637cd9` to `fa3d9037…3ac48e`. A JSON diff of the two files shows exactly those 8 `returns` leaves and nothing else. |

No discrepancy pointed to a defect in a migration, so nothing was escalated as a security issue.

These were defects in the reference tooling, not catalog discrepancies:

- **E1.** The capture's ACL array subqueries used `ORDER BY 1, 2, 3` over a one-column select. The first job, run
  49280634599, failed at the first capture with SQLSTATE 42P10. Fixed in e69ec7bc (`ORDER BY 1`, the same
  lexicographic order).
- **E2.** The server logs were appended at cluster shutdown, after `SHA256SUMS` was written, so `sha256sum -c`
  flagged `e17-server.log` and `x17-server.log`. The clusters are now stopped before summing.
- **E3.** On `pull_request` the checkout and the artefact name used the merge commit (`github.sha`). The job now
  checks out and names the PR head commit, so venue C replays exactly the commit venue A ran.

## Main merged at head 0098 (#357)

Main 83386f7a (#357, migration 0098) was merged into the branch. The derivation was re-derived from migration source
alone, sha256 `fa3d9037…3ac48e` → `fb44ce1a…ac03a7`. Compared with 84bbb931:

- Heads 0034–0097: unchanged, every leaf.
- Scope: gains `ledger_fx_settle` and `ledger_fx_settle_pending` (functions) and `ledger_fx_settlements` (read,
  rights and trigger relations).
- Head 0098 adds `ledger_fx_settle(p_donation uuid) → text` and `ledger_fx_settle_pending(p_max integer) → jsonb`.
  Both are plpgsql, volatile, SECURITY DEFINER, `search_path=pg_catalog, pg_temp`, owned by `hyperchat_owner`, and
  EXECUTE is the owner only (`REVOKE ALL … FROM` the runtime roles and PUBLIC). Their md5 values are `5a5811da…` and
  `b1aa101e…`.
- Head 0098 also re-renders `ledger_fx_unsettled`. Its body md5 goes from `05da1dbe…` to `ac607d5d…`. The signature,
  owner and owner-only ACL are unchanged (re-revoked).
- Head 0098 adds `ledger_fx_settlements`:
  - owned by `hyperchat_owner`;
  - 0007's default privileges are revoked; `hyperchat_readonly` has SELECT only; on PG17 the owner rows include
    MAINTAIN;
  - no column ACL;
  - triggers `ledger_fx_settlements_append_only` (BEFORE ROW UPDATE OR DELETE, tgtype 27) and
    `…_append_only_truncate` (BEFORE STATEMENT TRUNCATE, tgtype 34), both on `ledger_entries_append_only`.

Every value equals `HEAD_DELTAS["0098"]`, which #357 wrote independently. The captured 0098 catalog equals the
derivation (A = B), and head 0098 was appended to the venue-A manifest from run 49297728056's artefact.

## Negative tests (fail-first)

`backend/tests/payments/test_phase2b_gate.py` runs in the unit job. Its fixtures are venue A's own 0034 and 0097
`.cat.json` captures under `database/phase2b/evidence/captures`. Their sha256 must equal the committed venue-A
manifest. Each component has at least one perturbation that must report its specific problem code. Before each
perturbation, the test asserts that the code is absent from the pristine catalog. The pristine catalog must report no
structural problem, and it must still report the unverified components.

| Component | Perturbations (each at 0034 and 0097) | Problem code |
|-----------|----------------------------------------|--------------|
| A1 function ACL | extra EXECUTE grant; a baseline grant revoked | `function_acl:…`, `function_acl_missing:…` |
| A2 migrator → owner edge | inherit_option true; set_option false | `role_edge:hyperchat_migrator->hyperchat_owner` |
| A3 function texts | identity arguments; return type; proconfig search_path | `function_attr:args`, `function_attr:returns`, `search_path` |
| A4 trigger pins | tgtype; args; deferrable; constraint trigger | `trigger_binding:type`, `…:args`, `…:constraint` |
| B1 schema public | owner; extra ACL entry | `ownership:schema_public`, `schema_acl:schema_public:…` |
| B2 prosrc md5 | `set_updated_at`; `donations_require_eligible_creator` | `body_drift` |
| B3 table / column ACL | extra table privilege; owner MAINTAIN revoked (PG17); extra column privilege | `table_acl:…`, `table_acl_missing:…:MAINTAIN`, `column_acl:…` |
| B4 alembic_version | owner | `ownership:alembic_version` |

That is 19 perturbations per head, 38 in total, plus the 2 pristine checks and 4 gate tests: 44 tests. The DB-level
negatives (`test_i10_act_*`, in both the integration job and the Phase 2B E17 / X17 runs) cover the same rows on a
live server.

The B1–B4 comparisons were already active in `i10_problems`: `I10_ACTIVE_COMPARISONS` is I1–I16. Phase 2B
confirms their values; it adds no comparison. `SKIPPED_COMPARISONS` keeps its texts until the closing PR, so I10 stays
fail-closed.

## The gate that keeps Phase 2B open

- `database/phase2b/manifest.py` records, per head, the sha256 of `<head>.json` and `<head>.cat.json`. Each venue
  writes its own `manifest.json`. Every reference run must reproduce the committed
  `database/phase2b/evidence/venue-a-github-pg17.manifest.json` (`--check`). The verifier report is not in the
  manifest because it carries verify.py's component texts, which change when Phase 2B closes.
- `manifest.gate`, tested in `test_phase2b_gate.py`, works as follows:
  - Setting `I10_BASELINE_CONFIRMED = True` or emptying `SKIPPED_COMPARISONS` requires a committed
    `database/phase2b/evidence/venue-c-oci-pg17.manifest.json`.
  - That file must equal venue A's for every head.
  - Venue A must cover every registered head.
  - Without venue C the gate refuses, and this is tested.
- Closing Phase 2B is a separate PR: venue C's manifest, its record below, and the flip. See runbook step 8.

## Environment (venue A, run 49297728056)

| Item | Value |
|------|-------|
| Runner | GitHub-hosted `ubuntu-24.04`, ImageOS `ubuntu24`, ImageVersion `20261129.29.1`, X64, kernel `7.0.0-1020-azure` |
| OS | Ubuntu 24.04.5 LTS (noble) |
| PostgreSQL | PGDG `postgresql-17` = `postgresql-client-17` = `17.12-1.pgdg24.04+1`; server `17.12 (Ubuntu 17.12-1.pgdg24.04+1)`, gcc 13.3.0, 64-bit; `server_version_num` 170012 |
| Cluster | `initdb --encoding=UTF8 --locale=C.UTF-8 --data-checksums`, `listen_addresses=127.0.0.1`, trust on loopback only; data checksums on |
| Bootstrap | `deploy/postgres/roles.sql` sha256 `878c70e1…b071`; `deploy/postgres/setup_cluster.sh` (its three database statements, read from the file) sha256 `0f59f60c…a796`; migrations 0001 → each head as `hyperchat_migrator` (`database/migrations/env.py` `d772ec6d…79cf3`, migrations tree `38868a0b89067fd1ef9b206193391e49b4bc4453`) |
| Python | 3.14.10; psycopg 3.3.6, alembic 1.20.0, SQLAlchemy 2.1.3, pytest 9.1.1 |
| Commit | a8fa664e2592fbf041e664ae1c83521d55f82b49 (the PR head itself, worktree clean); `environment.json` records it |
| Secrets | none: the job reads no repository secret; every role is created by `roles.sql` without a password |

`libpq5 19.0-2.pgdg24.04+1` appears in the package list because the PGDG repository ships the newest client library.
The server, `psql` and `pg_dump` are 17.12. The catalog is read by the server, so the client library cannot change it.

## Artefacts and checksums

- CI artefact `phase2b-i10-pg17-<commit>` for each run, kept 90 days. Contents: per-head captures and verifier
  reports, `compare-report.json`, the committed derivation, `manifest.json`, the JUnit files, the server logs,
  `environment.json` and `SHA256SUMS`.
- Derivation: `database/phase2b/derived/i10-derivation-pg17.json`, sha256
  `fb44ce1a2dc6499f04059c3b6fe34c5376978ab5a7f2de458c1d397e2dac03a7`. `derive_i10.py --check` runs in every
  reference run.
- Venue-A manifest: `database/phase2b/evidence/venue-a-github-pg17.manifest.json`, sha256
  `b3ac8d2238fc0591c6191c8ab2631648df9967d63193c1be9a0a223cddfe1353`.
- Fixtures: `0034.cat.json` `d25b4965…c169`, `0097.cat.json` `c2d95012…6161`. Both equal the manifest entries.

**Disposal.** A GitHub-hosted runner is a fresh VM for each job, and GitHub destroys it when the job ends. The clusters
are also stopped and their data directories removed by the script. Nothing persists except the uploaded artefact.

## Scope limits (stated, not blocking)

- Both the derivation and the capture are scoped by the verifier's registered names (`verify.all_heads()`: functions,
  read and rights relations, trigger relations). A function or relation in `public` that no head registers is outside
  I10's baseline on both sides. Other invariants and reviews cover it.
- Venue B models the SQL forms the migrations use. Anything else fails closed (`Unmodelled`). The DO blocks with DDL
  are classified one by one (0043 is modelled; 0046 and 0081 are out of I10 scope).

## Venue C

Not run. This section is filled in by the closing PR: instance OCID, image, run date, tarball sha256, the venue-C
`manifest.json` sha256 (it must equal the committed venue-A manifest) and the terminate time.
