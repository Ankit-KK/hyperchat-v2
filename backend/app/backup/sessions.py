"""After a whole-database restore: end every session of the restored database, then prove it (docs/backup-recovery.md).

    python -m app.backup.sessions --dsn "host=... port=... dbname=... user=..." --confirm-database NAME [--check-only]

A backup holds the sessions as they were then: one ended since (sign-out, password reset, an admin's revocation) would
work again. Both kinds are ended: creators' and administrators' (sessions) and agency owners' (agency_sessions, 0063).
Run it as the schema owner or postgres BEFORE any service starts. --check-only changes nothing. Output: one JSON object
with counts only; "absent" names agency_sessions when the database does not have it (right only for a set from before
0063). Exit 0: no session is open; 1: some still are (the restore is not finished); 2: refused (another database name, no
connection, or no public.sessions: an empty database, a failed restore or another cluster proves nothing).
"""

import argparse
import json
import sys

import psycopg

TABLES = ("sessions", "agency_sessions")


class NotRestored(Exception):
    """No public.sessions: this is not a restored HyperChat database."""


def run(conn: psycopg.Connection, *, check_only: bool) -> dict:
    """{"ended": {table: n}, "still_open": {table: n}, "absent": [table]}; the ending is committed before the open ones
    are counted. Only agency_sessions may be absent (an older set); without public.sessions: NotRestored."""
    tables = [t for t in TABLES if conn.execute("SELECT to_regclass(%s)", (f"public.{t}",)).fetchone()[0]]
    if "sessions" not in tables:
        raise NotRestored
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
    args = parser.parse_args(argv)
    try:
        with psycopg.connect(args.dsn, autocommit=True) as conn:
            if conn.info.dbname != args.confirm_database:
                print("refused: --confirm-database is not the connected database", file=sys.stderr)
                return 2
            result = run(conn, check_only=args.check_only)
    except NotRestored:
        print("refused: this database has no table public.sessions (empty, the restore failed, or another cluster)",
              file=sys.stderr)
        return 2
    except psycopg.OperationalError as exc:
        print(f"refused: {type(exc).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if not any(result["still_open"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())
