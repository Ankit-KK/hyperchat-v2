"""After a whole-database restore: end every OBS link of the restored database, then prove it (docs/backup-recovery.md).

    python -m app.backup.obs_links --dsn "host=... port=... dbname=... user=..." --confirm-database NAME [--check-only]

A backup holds the links as they were then: one revoked since would work again (owner, 2026-12-16: a restore must NEVER
reactivate a revoked link). Run it as the schema owner or postgres BEFORE the API starts; creators then make new links.
From migration 0121 on the API also refuses, by itself, every link made in another database. A set from before it, a
restore into the same database and a copy of the server's disk do not have that mark, so this step is always required.
When no link is usable it records this database as verified (obs_link_restore_checks, from 0121): until then the API
shows no link. --check-only changes nothing. Output: one JSON object with counts only. Exit 0: no link is usable; 1:
some still are
(the restore is not finished); 2: refused (another database name, or no connection).
"""

import argparse
import json
import sys

import psycopg

USABLE = "is_active IS TRUE AND (revoked_at IS NULL OR revoked_at > now())"


def run(conn: psycopg.Connection, *, check_only: bool) -> dict:
    """{"revoked", "still_usable", "reveal_verified"}; the revocation is committed before the count is read."""
    revoked = 0
    if not check_only:
        with conn.transaction():
            revoked = conn.execute(f"UPDATE public.obs_tokens SET is_active = false, revoked_at = now() WHERE {USABLE}"
                                   ).rowcount
    verified = False
    with conn.transaction():
        usable = conn.execute(f"SELECT count(*) FROM public.obs_tokens WHERE {USABLE}").fetchone()[0]
        gate = conn.execute("SELECT to_regclass('public.obs_link_restore_checks')").fetchone()[0]
        if usable == 0 and not check_only and gate:
            # Q-126 R3: this database is now verified; the API shows links again (new ones: the old ones are ended)
            conn.execute("INSERT INTO public.obs_link_restore_checks (home, revoked, still_usable) "
                         "VALUES (public.obs_link_home(), %s, 0) ON CONFLICT (home) DO NOTHING", (revoked,))
            verified = True
    return {"revoked": revoked, "still_usable": usable, "reveal_verified": verified}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.backup.obs_links", description=__doc__.splitlines()[0])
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
    except psycopg.OperationalError as exc:
        print(f"refused: {type(exc).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result["still_usable"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
