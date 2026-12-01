#!/usr/bin/env bash
# Run a command that fetches from an external service (an image registry, an apt mirror) with a bounded retry:
# 5 attempts, waiting 10, 20, 40 and 80 s between them, then fail loudly with the command's own exit code.
# Used by .github/workflows/ci.yml for every docker pull and, inside the containers (the repository is mounted at
# /repo), for apt-get. A transient registry quota or mirror outage no longer turns main red; a lasting one still does.
#
#   bash .github/scripts/retry.sh docker pull mirror.gcr.io/library/nginx:1.28
#
# RETRY_DELAYS overrides the waits (space-separated seconds; its count + 1 is the number of attempts), for tests only.
set -uo pipefail

[ "$#" -gt 0 ] || { echo "retry.sh: no command given" >&2; exit 2; }
read -r -a delays <<< "${RETRY_DELAYS:-10 20 40 80}"
attempt=1
while true; do
  "$@"
  rc=$?
  [ "$rc" -eq 0 ] && exit 0
  if [ "$attempt" -gt "${#delays[@]}" ]; then
    echo "retry.sh: FAILED after $attempt attempts (exit $rc): $*" >&2
    exit "$rc"
  fi
  wait=${delays[$((attempt - 1))]}
  echo "retry.sh: attempt $attempt failed (exit $rc), retrying in ${wait}s: $*" >&2
  sleep "$wait"
  attempt=$((attempt + 1))
done
