#!/usr/bin/env bash
# Gate P-3: a release that contains the platform-fee route (backend/app/routers/ledger_fee_rates.py) needs migration
# 0102's protections in the database: a passkey grant and the 366-day limit, enforced by the database itself.
# Run as root on the server; it changes nothing. Exit 0 = OK, 1 = refuse / FAIL, 2 = usage.
#
#   bash deploy/tools/check-fee-protections.sh pre  dev|prod <release-id>   before `alembic upgrade`: the release carries
#        migration 0102 with both rules
#   bash deploy/tools/check-fee-protections.sh post dev|prod <release-id>   after the upgrade, a restore or a downgrade
#        (and at any time): the database head is 0102 or later AND the catalog holds the protections this release
#        asks for (its own backend/app/ledger/fee_protections.sql, the query the route runs). The head alone never passes
#
# A release without the route needs neither: OK. The release steps (deploy/README.md) run `pre` and `post`; a FAIL stops
# the release. This check helps only when they call it. The real barrier is the route's own refusal.
# HYPERCHAT_CHECK_PSQL / _PREFIX exist only for tests/test_deploy_fee_protections.py.
set -uo pipefail

usage() { echo "usage: $0 pre|post dev|prod <release-id>" >&2; exit 2; }
MODE="${1:-}"; ENV_="${2:-}"; ID="${3:-}"
case "$MODE" in pre | post) ;; *) usage ;; esac
case "$ENV_" in
  dev)  API=/opt/hyperchat;      PORT=5433; DB=hyperchat_dev ;;
  prod) API=/opt/hyperchat-prod; PORT=5432; DB=hyperchat ;;
  *) usage ;;
esac
[[ "$ID" =~ ^[0-9a-f]{7,40}$ ]] || usage  # a commit prefix: never a path
PSQL="${HYPERCHAT_CHECK_PSQL:-psql}"
REL="${HYPERCHAT_CHECK_PREFIX:-}$API/releases/$ID"
QUERY="$REL/backend/app/ledger/fee_protections.sql"

fail() { echo "FAIL  $1"; exit 1; }  # every check fails closed: "could not check" is never OK

[ -f "$REL/backend/app/main.py" ] || fail "$API/releases/$ID is not a readable release"
grep -rqs --include='*.py' 'set_creator_rate' "$REL/backend/app"; RC=$?
case "$RC" in
  0) ;;
  1) echo "OK    release $ID has no platform-fee route"; exit 0 ;;
  *) fail "release $ID could not be searched for the platform-fee route" ;;
esac
{ [ -f "$QUERY" ] && [ -r "$QUERY" ] && [ -s "$QUERY" ]; } \
  || fail "release $ID has the platform-fee route but not its protection query (backend/app/ledger/fee_protections.sql)"

if [ "$MODE" = pre ]; then
  FILES=("$REL"/database/migrations/versions/0102_*.py)
  { [ "${#FILES[@]}" -eq 1 ] && [ -f "${FILES[0]}" ]; } \
    || fail "release $ID has the platform-fee route but not exactly one migration 0102: do not deploy it"
  for RULE in step_up_required effective_too_far; do
    grep -q "'$RULE'::text" "${FILES[0]}" || fail "migration 0102 in release $ID has no $RULE rule: do not deploy it"
  done
  echo "OK    release $ID carries migration 0102 with both rules: migrate, then run '$0 post $ENV_ $ID'"
  exit 0
fi

query() { "$PSQL" -X -q -v ON_ERROR_STOP=1 -p "$PORT" -d "$DB" -U hyperchat_readonly -tA 2>/dev/null; }
HEAD="$(query <<<'SELECT version_num FROM public.alembic_version;')" || fail "the database head could not be read"
[[ "$HEAD" =~ ^[0-9]{4}$ ]] || fail "the database head could not be read"
[ "$HEAD" \< "0102" ] && fail "database head $HEAD is before 0102: release $ID must not serve this database"
STATE="$(query <"$QUERY")" || fail "the protections of the platform fee could not be read (head $HEAD)"
[ "$STATE" = protected ] || fail "database head $HEAD, but the platform fee is not protected (${STATE:-no answer})"
echo "OK    database head $HEAD and the platform fee is protected (passkey grant and 366-day limit in the database)"
