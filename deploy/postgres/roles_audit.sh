#!/usr/bin/env bash
# Print the role drift audit (Strix run 13) as SQL for psql as the cluster superuser; changes nothing by itself:
#   bash deploy/postgres/roles_audit.sh | (cd / && sudo -u postgres psql -X -q -At -v ON_ERROR_STOP=1 \
#       -h /var/run/postgresql -p <port> -d postgres -f -)
# In ONE transaction that is rolled back, it snapshots every role (pg_roles, all attributes and settings) and every
# membership (grantor and options), runs roles.sql (beside this script), snapshots again and prints the differences,
# i.e. exactly what roles.sql would change: a missing role, a drifted attribute, connection limit or setting, a stray
# membership or a designed one with other options. It also prints any HyperChat role with a password (the design has
# none: every login is peer over the Unix socket). No output = the roles are as designed. An error from roles.sql
# (e.g. a membership it cannot revoke) is an error here too. Not covered: drift roles.sql does not set, such as an
# extra per-role setting it never names. deploy/check_isolation.sh runs it on the live cluster.
set -euo pipefail
ROLES_SQL="$(dirname "$0")/roles.sql"
[ -r "$ROLES_SQL" ] || { echo "roles_audit: cannot read $ROLES_SQL" >&2; exit 2; }
cat <<'SQL'
SET client_min_messages = warning;
BEGIN;
CREATE TEMP VIEW hc_roles_now AS
  SELECT 'role ' || r.rolname AS k, (to_jsonb(r) - 'oid')::text AS v FROM pg_roles r
  UNION ALL
  SELECT 'membership ' || a.rolname || ' -> ' || b.rolname,
         ((to_jsonb(am) - 'oid' - 'roleid' - 'member' - 'grantor') || jsonb_build_object('grantor', g.rolname))::text
  FROM pg_auth_members am JOIN pg_roles a ON a.oid = am.roleid JOIN pg_roles b ON b.oid = am.member
  LEFT JOIN pg_roles g ON g.oid = am.grantor;
CREATE TEMP TABLE hc_roles_before AS SELECT * FROM hc_roles_now;
SQL
cat "$ROLES_SQL"
cat <<'SQL'

SELECT line FROM (
  SELECT 'would change: ' || k || ': ' || coalesce(b.v, 'absent') || ' -> ' || coalesce(n.v, 'absent') AS line
  FROM (SELECT * FROM hc_roles_before EXCEPT SELECT * FROM hc_roles_now) b
  FULL JOIN (SELECT * FROM hc_roles_now EXCEPT SELECT * FROM hc_roles_before) n USING (k)
  UNION ALL
  SELECT 'password set: ' || rolname FROM pg_authid WHERE rolname LIKE 'hyperchat\_%' AND rolpassword IS NOT NULL
) d ORDER BY line;
ROLLBACK;
SQL
