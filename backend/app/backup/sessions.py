"""After a whole-database restore: end every session of the restored database, then prove it (docs/backup-recovery.md).

    python -m app.backup.sessions --dsn "host=... port=... dbname=... user=..." --confirm-database NAME \
        [--check-only] [--set-before-0063]

A backup holds the sessions as they were then: one ended since (sign-out, password reset, an admin's revocation) would
work again. Both kinds are ended: creators' and administrators' (sessions) and agency owners' (agency_sessions, 0063).
Run it as the schema owner or postgres BEFORE any service starts. --check-only changes nothing. Output: one JSON object
with counts, and "database": the name, the oid and the newest migration of the database it really worked on. The old
and the restored database both have sessions, and a rename swaps their names but never their oids, so the runbook
compares the oid. Exit 0: no session is open; 1: some still are (the restore is not finished); 2: refused, nothing
changed (another database name, no connection, no public.sessions: an empty database, a failed restore or another
cluster proves nothing; or no public.agency_sessions without --set-before-0063, which says that the set is older than
that table).
"""

import argparse
import json
import sys

import psycopg

TABLES = ("sessions", "agency_sessions")


class NotRestored(Exception):
    """A sessions table is missing: this is not the restored HyperChat database, or not all of it."""


def identity(conn: psycopg.Connection) -> dict:
    """Which database this is: a rename changes the name, never the oid."""
    name, oid, versioned = conn.execute(
        "SELECT datname, oid::bigint, to_regclass('public.alembic_version') IS NOT NULL "
        "FROM pg_database WHERE datname = current_database()").fetchone()
    row = conn.execute("SELECT version_num FROM public.alembic_version").fetchone() if versioned else None
    return {"name": name, "oid": oid, "migration": row[0] if row else None}


def run(conn: psycopg.Connection, *, check_only: bool, before_0063: bool = False) -> dict:
    """{"ended": {table: n}, "still_open": {table: n}, "absent": [table]}; the ending is committed before the open ones
    are counted. NotRestored, before any change, without public.sessions, or without public.agency_sessions unless the
    caller says that the set is from before 0063."""
    tables = [t for t in TABLES if conn.execute("SELECT to_regclass(%s)", (f"public.{t}",)).fetchone()[0]]
    if "sessions" not in tables:
        raise NotRestored("no table public.sessions (empty, the restore failed, or another cluster)")
    if len(tables) < len(TABLES) and not before_0063:
        raise NotRestored("no table public.agency_sessions; only a set from before migration 0063 has none "
                          "(then add --set-before-0063)")
    ended = {}
    if not check_only:
        with conn.transaction():
            for t in tables:
                ended[t] = conn.execute(f"UPDATE public.{t} SET revoked_at = now() WHERE revoked_at IS NULL").rowcount
    still_open = {t: conn.execute(f"SELECT count(*) FROM public.{t} WHERE revoked_at IS NULL").fetchone()[0]
                  for t in tables}
    return {"ended": ended, "still_open": still_open, "absent": [t for t in TABLES if t not in tables]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.backup.sessions", description=__doc__.splitlines()[0])
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--confirm-database", required=True, help="the restored database's exact name")
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--set-before-0063", action="store_true", help="the set is older than public.agency_sessions")
    args = parser.parse_args(argv)
    try:
        with psycopg.connect(args.dsn, autocommit=True) as conn:
            if conn.info.dbname != args.confirm_database:
                print("refused: --confirm-database is not the connected database", file=sys.stderr)
                return 2
            result = {"database": identity(conn),
                      **run(conn, check_only=args.check_only, before_0063=args.set_before_0063)}
    except NotRestored as exc:
        print(f"refused: this database has {exc}", file=sys.stderr)
        return 2
    except psycopg.OperationalError as exc:
        print(f"refused: {type(exc).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if not any(result["still_open"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())
