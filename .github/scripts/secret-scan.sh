#!/usr/bin/env bash
# CI secret scan (audit T25): gitleaks, pinned by version and release checksum, over the full git history of the
# checkout (every commit reachable from HEAD, the PR's own commits included) with .gitleaks.toml (default rules +
# reviewed allow-lists). Any finding fails the job; findings are printed redacted, never the value.
#
#   bash .github/scripts/secret-scan.sh            (from the repository root, with full history: fetch-depth 0)
#
# Before the real scan a control plants a synthetic, randomly generated token in a throwaway repository, once in an
# ordinary file and once in an allow-listed test file, and requires gitleaks to report both: a broken binary, config
# or an over-broad allow-list cannot pass silently. Version policy: a release at least two weeks old; update
# VERSION and SHA256 together from the release's own checksums file.
set -euo pipefail

VERSION=8.30.1  # released 2026-03-21
SHA256=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb  # gitleaks_8.30.1_linux_x64.tar.gz
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
CONFIG="$ROOT/.gitleaks.toml"
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT

bash "$ROOT/.github/scripts/retry.sh" curl -fsSLo "$WORK/gitleaks.tgz" \
    "https://github.com/gitleaks/gitleaks/releases/download/v$VERSION/gitleaks_${VERSION}_linux_x64.tar.gz"
echo "$SHA256  $WORK/gitleaks.tgz" | sha256sum -c --quiet - || { echo "FAIL gitleaks checksum mismatch" >&2; exit 1; }
tar -xzf "$WORK/gitleaks.tgz" -C "$WORK" gitleaks
GL="$WORK/gitleaks"
[ "$("$GL" version)" = "$VERSION" ] || { echo "FAIL unexpected gitleaks version" >&2; exit 1; }

# Control: a GitHub-token-shaped random value (never a real token) in a fresh repository must be reported in both files.
C="$WORK/control"; mkdir -p "$C/backend/tests"
token="ghp_$(od -An -tx1 -N18 /dev/urandom | tr -d ' \n')"  # 36 random hex characters
echo "TOKEN = \"$token\"" > "$C/app.py"
echo "TOKEN = \"$token\"  # \"Invited-Pass-42\"" > "$C/backend/tests/test_x.py"  # an allow-listed value on the line too
git -C "$C" init -q && git -C "$C" add -A
git -C "$C" -c user.name=ci -c user.email=ci@invalid commit -qm control
set +e
"$GL" git "$C" --config "$CONFIG" --no-banner --redact --exit-code 1 --report-format json --report-path "$WORK/c.json" \
    >/dev/null 2>&1
rc=$?
set -e
found=$(grep -o '"File": *"[^"]*"' "$WORK/c.json" | sort -u | tr '\n' ' ')
[ "$rc" -eq 1 ] && [[ "$found" == *'"app.py"'* ]] && [[ "$found" == *'"backend/tests/test_x.py"'* ]] \
    || { echo "FAIL control: the planted token was not reported in both files (exit $rc; files: $found)" >&2; exit 1; }
echo "control: planted token reported in an ordinary and an allow-listed test file"

git -C "$ROOT" rev-parse --is-shallow-repository | grep -qx false \
    || { echo "FAIL shallow clone: the scan needs the full history (actions/checkout fetch-depth: 0)" >&2; exit 1; }
# --log-opts=HEAD: only history reachable from the checked-out commit (gitleaks' default is every ref, i.e. other
# people's unmerged branches too).
"$GL" git "$ROOT" --log-opts=HEAD --config "$CONFIG" --no-banner --redact --exit-code 1 --verbose
echo "secret scan: no findings in $(git -C "$ROOT" rev-list --count HEAD) commits"
