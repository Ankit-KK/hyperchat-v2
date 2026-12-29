"""After a whole-database restore: end every open emailed link of the restored database, and the partner keys that are
named, then prove it (docs/backup-recovery.md).

    python -m app.backup.links --dsn "host=... port=... dbname=... user=..." --confirm-database NAME [--check-only]
                                [--partner-key ID ...]

A backup holds the links as they were then. This ends password reset links (accounts and agency owners), account
invitations, agency owner invitations, agency invitations to creators, and the confirmation links of applications and
accounts: each one that was never used and never ended, whether or not its time has run out. Sessions and OBS links have
their own steps (app.backup.sessions, app.backup.obs_links). Run it as the schema owner or postgres BEFORE any service
starts. It sends nothing; whoever still needs a link asks for a new one, or is invited again. --check-only changes nothing.
A partner key is ended only when --partner-key names its id (app.backup.rights lists them); no other key is touched.
"partner_keys" counts the named ones, those ended now, those of them that still work, and the working ones not named.
Output: one JSON object with counts per table, "absent" (each table that the set is too old for, and the migration that
made it), "database" and "other_databases", as app.backup.sessions prints them. Exit 0: no link is open and no named key
works; 1: otherwise (the restore is not finished); 2: refused, nothing changed (another database name, not
the only open database of the environment (app.backup.databases), a missing table that the database's migration number
should have, or an id that is no partner key); or "not completed": the connection or the server failed, and what was
already ended stays ended. Run it again.
"""

import argparse
import json
import sys
import uuid

import psycopg

from app.backup.databases import WrongDatabase, identity, require_only_open
from app.backup.sessions import NotRestored

# table: (the migration that made it, an open link, how it is ended)
_UNUSED = ("used_at IS NULL", "used_at = now()")
LINKS = {
    "password_reset_tokens": ("0002", *_UNUSED),
    "user_invites": ("0008", "accepted_at IS NULL AND revoked_at IS NULL", "revoked_at = now()"),
    "user_email_tokens": ("0051", *_UNUSED),
    "signup_confirm_tokens": ("0051", *_UNUSED),
    "agency_owner_invites": ("0063", "accepted_at IS NULL AND revoked_at IS NULL", "revoked_at = now()"),
    "agency_invitations": ("0064", "redeemed_at IS NULL AND revoked_at IS NULL", "revoked_at = now()"),
    "agency_password_reset_tokens": ("0079", *_UNUSED),
}


def absent(conn: psycopg.Connection, since: dict[str, str]) -> dict[str, str]:
    """The tables this database does not have, each with the migration that made it. NotRestored unless the database's own
    migration number is older than that: a missing table is never taken for an old set without this proof."""
    gone = {t: m for t, m in since.items() if not conn.execute("SELECT to_regclass(%s)", (f"public.{t}",)).fetchone()[0]}
    migration = identity(conn)["migration"]
    if not migration:
        raise NotRestored("no migration number (empty, the restore failed, or another cluster)")
    if wrong := [t for t, m in gone.items() if migration >= m]:
        raise NotRestored(f"migration {migration}, but no table {', '.join(f'public.{t}' for t in wrong)}")
    return gone


def run(conn: psycopg.Connection, *, check_only: bool, partner_keys: list[uuid.UUID] | tuple = ()) -> dict:
    """{"ended": {table: n}, "still_open": {table: n}, "absent": {table: migration}, "partner_keys": {...}}; the ending of
    all of it is one transaction, committed before what is left is counted."""
    gone = absent(conn, {t: link[0] for t, link in LINKS.items()})
    named = sorted(set(partner_keys))
    known = {r[0] for r in conn.execute("SELECT id FROM public.partner_api_keys WHERE id = ANY(%s::uuid[])", (named,))}
    if wrong := [str(k) for k in named if k not in known]:
        raise NotRestored(f"no partner key {', '.join(wrong)}")
    here = {t: link[1:] for t, link in LINKS.items() if t not in gone}
    ended, keys_ended = {}, 0
    if not check_only:
        with conn.transaction():
            for t, (is_open, end) in here.items():
                ended[t] = conn.execute(f"UPDATE public.{t} SET {end} WHERE {is_open}").rowcount
            keys_ended = conn.execute("UPDATE public.partner_api_keys SET revoked = true WHERE id = ANY(%s::uuid[]) AND NOT revoked",
                                      (named,)).rowcount
    still_open = {t: conn.execute(f"SELECT count(*) FROM public.{t} WHERE {is_open}").fetchone()[0]
                  for t, (is_open, _) in here.items()}
    working, others = conn.execute(
        "SELECT count(*) FILTER (WHERE id = ANY(%s::uuid[])), count(*) FILTER (WHERE id <> ALL(%s::uuid[])) "
        "FROM public.partner_api_keys WHERE NOT revoked", (named, named)).fetchone()
    return {"ended": ended, "still_open": still_open, "absent": gone, "partner_keys": {
        "named": len(named), "ended": keys_ended, "still_working": working, "working_not_named": others}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.backup.links", description=__doc__.split("\n\n")[0])
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--confirm-database", required=True, help="the restored database's exact name")
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--partner-key", action="append", type=uuid.UUID, default=[], metavar="ID",
                        help="end this partner key too (its id, from app.backup.rights); repeat for each key")
    args = parser.parse_args(argv)
    try:
        with psycopg.connect(args.dsn, autocommit=True) as conn:
            if conn.info.dbname != args.confirm_database:
                print("refused: --confirm-database is not the connected database", file=sys.stderr)
                return 2
            others = require_only_open(conn)
            result = {"database": identity(conn), "other_databases": others,
                      **run(conn, check_only=args.check_only, partner_keys=args.partner_key)}
    except NotRestored as exc:
        print(f"refused: this database has {exc}", file=sys.stderr)
        return 2
    except WrongDatabase as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except psycopg.OperationalError as exc:
        print(f"not completed: {type(exc).__name__}; run it again", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 1 if any(result["still_open"].values()) or result["partner_keys"]["still_working"] else 0


if __name__ == "__main__":
    sys.exit(main())
