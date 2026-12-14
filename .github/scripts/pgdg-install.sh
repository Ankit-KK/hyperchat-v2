#!/usr/bin/env bash
# Install ONE pinned PostgreSQL major's binaries (pg_dump, pg_restore, psql, initdb, pg_ctl) from the official PGDG
# apt repository on the CI runner, so the backup / restore tests run against tools matching the test server instead
# of skipping (CI audit: they skipped on every run). Run as root:
#
#   sudo bash .github/scripts/pgdg-install.sh 17      (binaries in /usr/lib/postgresql/17/bin)
#   sudo bash .github/scripts/pgdg-install.sh 17 17.12-1.pgdg24.04+1   (Phase 2B: that exact Debian version only)
#
# The signing key is fetched through retry.sh and accepted only with the pinned fingerprint; the repository is
# limited to that key (Signed-By); signature checking stays on (the repository is never marked trusted). No
# cluster is created or started: the job's own PostgreSQL keeps port 5432. Packages are installed by apt-install.sh.
set -euo pipefail

MAJOR="${1:-}"
EXACT="${2:-}"  # optional: the exact Debian version of postgresql-$MAJOR and postgresql-client-$MAJOR
case "$MAJOR" in 15 | 17) ;; *) echo "pgdg-install.sh: major must be 15 or 17" >&2; exit 2 ;; esac
case "$EXACT" in "" | "$MAJOR".*) ;; *) echo "pgdg-install.sh: version $EXACT is not of major $MAJOR" >&2; exit 2 ;; esac
HERE=$(cd "$(dirname "$0")" && pwd)
FPR=B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8  # PostgreSQL Debian Repository signing key (ACCC4CF8)
KEYRING=/usr/share/keyrings/pgdg.gpg
CODENAME=$(. /etc/os-release && echo "$VERSION_CODENAME")
[ -n "$CODENAME" ] || { echo "pgdg-install.sh: no VERSION_CODENAME in /etc/os-release" >&2; exit 2; }

work=$(mktemp -d); trap 'rm -rf "$work"' EXIT
bash "$HERE/retry.sh" curl -fsSL -o "$work/key.asc" https://www.postgresql.org/media/keys/ACCC4CF8.asc
got=$(gpg --show-keys --with-colons "$work/key.asc" | awk -F: '$1 == "fpr" {print $10; exit}')
[ "$got" = "$FPR" ] || { echo "pgdg-install.sh: signing key fingerprint '$got' is not the pinned $FPR" >&2; exit 1; }
gpg --dearmor < "$work/key.asc" > "$KEYRING"
cat > /etc/apt/sources.list.d/pgdg.sources <<EOF
Types: deb
URIs: https://apt.postgresql.org/pub/repos/apt
Suites: $CODENAME-pgdg
Components: main
Signed-By: $KEYRING
EOF
# postgresql-common would create and start a cluster on install: never on the runner (the job's server owns 5432).
# The check compares before and after: GitHub's ubuntu image already ships PostgreSQL with a cluster of its own.
clusters() {  # every cluster postgresql-common knows (configuration and data directories), one per line
  # A fresh container has neither pg_lsclusters nor the directories yet: none of either means no cluster.
  # PGDG_TEST_ROOT: tests only (backend/tests/test_ci_workflow.py), a fake root for the two directories.
  { if command -v pg_lsclusters >/dev/null; then pg_lsclusters -h | awk '{print "cluster " $1 "/" $2 " port " $3 " " $4}'; fi
    ls -d "${PGDG_TEST_ROOT:-}"/etc/postgresql/*/* "${PGDG_TEST_ROOT:-}"/var/lib/postgresql/*/* 2>/dev/null || true; } | sort
}
before=$(clusters)
mkdir -p /etc/postgresql-common
echo "create_main_cluster = false" > /etc/postgresql-common/createcluster.conf
if [ -n "$EXACT" ]; then
  bash "$HERE/apt-install.sh" "postgresql-$MAJOR=$EXACT" "postgresql-client-$MAJOR=$EXACT"
  for pkg in "postgresql-$MAJOR" "postgresql-client-$MAJOR"; do
    v=$(dpkg-query -W -f='${Version}' "$pkg")
    [ "$v" = "$EXACT" ] || { echo "pgdg-install.sh: $pkg is $v, not the pinned $EXACT" >&2; exit 1; }
  done
else
  bash "$HERE/apt-install.sh" "postgresql-$MAJOR"
fi
bin="/usr/lib/postgresql/$MAJOR/bin"
for tool in pg_dump pg_restore psql initdb pg_ctl; do [ -x "$bin/$tool" ] || { echo "missing $bin/$tool" >&2; exit 1; }; done
"$bin/pg_dump" --version | grep -q "(PostgreSQL) $MAJOR\." || { echo "pgdg-install.sh: wrong pg_dump major" >&2; exit 1; }
after=$(clusters)
if [ "$after" != "$before" ]; then
  echo "pgdg-install.sh: the install created or changed a cluster:" >&2; diff <(echo "$before") <(echo "$after") >&2 || true
  exit 1
fi
echo "pgdg-install.sh: PostgreSQL $MAJOR binaries in $bin ($("$bin/pg_dump" --version)), no new cluster"
