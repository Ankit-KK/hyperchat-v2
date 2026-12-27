#!/usr/bin/env bash
# Before any service starts after a migration, a downgrade or a restore: the release `current` names and the database
# belong together. No release refuses the other side of migration 0118 by itself: on 0118 every signed-in request of an
# older one fails, and the release with 0118 cannot move a creator's owner or purge links without it.
# Run as root on the server; it changes nothing. Exit 0 = OK, 1 = FAIL (start nothing), 2 = usage.
#
#   bash check-release-head.sh dev|prod <release-id>
#
# OK only if `current` is releases/<release-id>, its newest migration is exactly the database's head, and the API's role
# may read password hashes before 0118 and not from 0118 on. Use the copy from the commit that contains 0118: the
# release to go back to has none. HYPERCHAT_CHECK_PSQL / _PREFIX exist only for tests/test_deploy_release_head.py.
set -uo pipefail

usage() { echo "usage: $0 dev|prod <release-id>" >&2; exit 2; }
ENV_="${1:-}"; ID="${2:-}"
case "$ENV_" in
  dev)  API=/opt/hyperchat;      PORT=5433; DB=hyperchat_dev ;;
  prod) API=/opt/hyperchat-prod; PORT=5432; DB=hyperchat ;;
  *) usage ;;
esac
[[ "$ID" =~ ^[0-9a-f]{7,40}$ ]] || usage  # a commit prefix: never a path
PSQL="${HYPERCHAT_CHECK_PSQL:-psql}"
ROOT="${HYPERCHAT_CHECK_PREFIX:-}$API"
fail() { echo "FAIL  $1. Start nothing."; exit 1; }  # "could not check" is never OK
query() { "$PSQL" -X -q -v ON_ERROR_STOP=1 -p "$PORT" -d "$DB" -U hyperchat_readonly -tAc "$1" 2>/dev/null; }

[ -d "$ROOT/releases/$ID" ] || fail "$API/releases/$ID does not exist"
[ "$(readlink -f "$ROOT/current")" = "$(readlink -f "$ROOT/releases/$ID")" ] || fail "$API/current is not release $ID"
NEWEST=""
for F in "$ROOT/releases/$ID/database/migrations/versions"/[0-9][0-9][0-9][0-9]_*.py; do  # in name order
  [ -f "$F" ] && NEWEST="$(basename "$F")"
done
NEWEST="${NEWEST:0:4}"
[ -n "$NEWEST" ] || fail "release $ID has no migrations"
HEAD="$(query 'SELECT version_num FROM public.alembic_version')" || fail "the database head could not be read"
[[ "$HEAD" =~ ^[0-9]{4}$ ]] || fail "the database head could not be read"
[ "$HEAD" = "$NEWEST" ] || fail "release $ID needs database head $NEWEST, the database is at $HEAD"
READS="$(query "SELECT has_column_privilege('hyperchat_app', 'public.users', 'password_hash', 'SELECT')")" \
  || fail "the rights of hyperchat_app could not be read"
if [ "$HEAD" \< "0118" ]; then WANT=t; else WANT=f; fi
[ "$READS" = "$WANT" ] || fail "hyperchat_app's right on password hashes is not that of head $HEAD (got '$READS')"
echo "OK    release $ID and the database are both at $HEAD, with that head's sign-in rights"
