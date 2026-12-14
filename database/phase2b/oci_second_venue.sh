#!/usr/bin/env bash
# Phase 2B venue C: the SAME reference run on a disposable OCI VM (Ubuntu 24.04), as root, inside the VM only.
# NOT RUN. Provisioning the VM is billable and needs its own owner approval (owner decision 2026-12-14: OCI is the
# independent second venue; nothing is provisioned without that go). Runbook: docs/operations/phase2b-i10-oci-second-venue.md
#
#   sudo PHASE2B_COMMIT=<40-hex commit of the venue-A run> bash oci_second_venue.sh
#
# The VM must be fresh (no PostgreSQL, no HyperChat data, no credentials of any kind, no route to DEV or production).
# Same commit, same PGDG build, same bootstrap and the same script as the GitHub-hosted run.
set -euo pipefail

: "${PHASE2B_COMMIT:?the exact commit of the venue-A run (40 hex)}"
[[ "$PHASE2B_COMMIT" =~ ^[0-9a-f]{40}$ ]] || { echo "PHASE2B_COMMIT must be a full 40-hex commit" >&2; exit 2; }
PG_VERSION=17.12 PG_DEB=17.12-1.pgdg24.04+1
REPO=https://github.com/Ankit-KK/hyperchat-v2.git
WORK=/root/phase2b-run SRC=/root/phase2b-src

[ "$(id -u)" = 0 ] || { echo "run as root on the disposable VM" >&2; exit 2; }
. /etc/os-release
[ "$VERSION_ID" = "24.04" ] || { echo "Ubuntu 24.04 expected (PGDG build $PG_DEB), found $VERSION_ID" >&2; exit 2; }
! command -v psql >/dev/null || { echo "refusing: PostgreSQL is already installed (not a fresh VM)" >&2; exit 2; }
[ ! -e "$WORK" ] && [ ! -e "$SRC" ] || { echo "refusing: $WORK or $SRC exists (not a fresh VM)" >&2; exit 2; }

apt-get update -qq && apt-get install -y -qq git curl ca-certificates gnupg python3 python3-venv >/dev/null
git clone -q "$REPO" "$SRC" && git -C "$SRC" checkout -q "$PHASE2B_COMMIT"
[ "$(git -C "$SRC" rev-parse HEAD)" = "$PHASE2B_COMMIT" ]
bash "$SRC/.github/scripts/pgdg-install.sh" 17 "$PG_DEB"

# initdb refuses to run as root: an unprivileged user runs the whole reference run
id phase2b >/dev/null 2>&1 || useradd --create-home --shell /bin/bash phase2b
chown -R phase2b: "$SRC"
sudo -u phase2b -H bash -euo pipefail -c "
  python3 -m venv ~/venv && ~/venv/bin/pip install -q -r '$SRC/backend/requirements-dev.txt'
  PHASE2B_PG_VERSION=$PG_VERSION PHASE2B_PG_DEB=$PG_DEB PHASE2B_VENUE=oci-disposable-vm PHASE2B_WORK=~/phase2b \
    PYTHON=\$HOME/venv/bin/python bash '$SRC/database/phase2b/reference_run.sh'"
tar -C /home/phase2b/phase2b -czf "/root/phase2b-venue-c-$PHASE2B_COMMIT.tar.gz" artefacts
sha256sum "/root/phase2b-venue-c-$PHASE2B_COMMIT.tar.gz"
echo "venue C complete: copy the tarball off, compare it with venue A (runbook step 5), then TERMINATE the instance."
