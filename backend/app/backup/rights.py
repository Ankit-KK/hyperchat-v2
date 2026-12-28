"""Who may do what in a database, as a list to compare before and after a restore (docs/backup-recovery.md).

    python -m app.backup.rights --dsn "host=... port=... dbname=... user=..." --confirm-database NAME > FILE

Reads only, in one read-only snapshot, as the schema owner or postgres. Prints sorted JSON with one row per line, so that
`diff` of two files names each row that changed: accounts (role, active, linked creator), linked Google sign-ins, passkeys
(state), partner keys (partner, revoked or not), creators (owner, status), approval settings, moderators, blocked donors,
identity decisions, agencies, their owners' accounts and their partnerships. Rows carry ids and states, and of a partner its
short name; no person's name, no address, hash or key. That is still personal data: keep the file as the runbook says.
Not in the list, because it would show an address or a secret: a changed email address and a changed password. Also not in
it: money, rates, contracts and consents. The runbook's table says how those are brought back.
"database" names the database that was read (name, oid, migration): that line differs between two databases, every other
line should not. "absent" names the tables that the database is too old for. A database older than 0046 is refused: the
approval settings are not complete before it.
Unlike the steps that change something it also reads a database while another one is open, so that a restored copy can be
compared with the running one. Exit 0: printed; 2: refused, nothing printed (another database name, no connection, or
a table or column is missing).
"""

import argparse
import json
import sys

import psycopg
from psycopg.rows import dict_row

from app.backup.databases import identity
from app.backup.links import absent
from app.backup.sessions import NotRestored

# section: (table, the migration that made it, the columns shown)
RIGHTS = {
    "accounts": ("users", "0002", "id::text, role, is_active, streamer_id::text"),
    "google_sign_ins": ("user_identities", "0002", "id::text, user_id::text, provider"),
    "passkeys": ("webauthn_credentials", "0025", "id::text, user_id::text, status"),
    "partner_keys": ("partner_api_keys", "0003", "id::text, partner_slug, revoked"),
    "creators": ("streamers", "0003", "id::text, user_id::text AS owner, status"),
    "approval_settings": ("streamers", "0003", """id::text, text_approval_required, voice_approval_required,
                          media_approval_required, moderation_mode, media_moderation_enabled, telegram_moderation_enabled,
                          discord_moderation_enabled"""),
    "moderators": ("streamers_moderators", "0003", """id::text, streamer_id::text, is_active, role::text, can_approve,
                   can_reject, can_hide_message, can_ban, can_replay, can_manage_mods"""),
    "blocked_donors": ("banned_donors", "0003", "id::text, streamer_id::text, is_active"),
    "identity_checks": ("kyc_sessions", "0022", """id::text, user_id::text, environment, provider_status,
                        approved_at::text, adverse_at::text"""),
    "identity_restrictions": ("kyc_restrictions", "0023", "id::text, streamer_id::text, reason, lifted_at::text"),
    "identity_grace": ("kyc_grace_grants", "0023", """id::text, streamer_id::text, owner_id::text, expires_at::text,
                       revoked_at::text"""),
    "identity_payout_holds": ("kyc_payout_holds", "0041", "id::text, user_id::text, reason, cleared_at::text"),
    "agencies": ("agencies", "0062", "id::text, status"),
    "agency_owners": ("agency_accounts", "0063", "id::text, agency_id::text, role, is_active"),
    "agency_partnerships": ("agency_affiliations", "0064", "id::text, agency_id::text, signup_id::text, state"),
}


def listing(conn: psycopg.Connection) -> dict:
    """{"database", "absent", section: [row]}, each section ordered by id; the caller makes the snapshot."""
    conn.execute("SET LOCAL TIME ZONE 'UTC'")  # the same moment is the same text on every server
    gone = absent(conn, {table: since for table, since, _ in RIGHTS.values()})
    found = {"database": identity(conn), "absent": gone}
    with conn.cursor(row_factory=dict_row) as cur:
        for section, (table, _, columns) in RIGHTS.items():
            if table not in gone:
                found[section] = cur.execute(f"SELECT {columns} FROM public.{table} t ORDER BY t.id").fetchall()
    return found


def text(found: dict) -> str:
    """JSON with one row per line."""
    def value(v) -> str:
        if isinstance(v, list) and v:
            return "[\n" + ",\n".join("  " + json.dumps(row, sort_keys=True) for row in v) + "\n ]"
        return json.dumps(v, sort_keys=True)
    return "{\n" + ",\n".join(f" {json.dumps(k)}: {value(found[k])}" for k in sorted(found)) + "\n}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.backup.rights", description=__doc__.splitlines()[0])
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--confirm-database", required=True, help="the exact name of the database to read")
    args = parser.parse_args(argv)
    try:
        with psycopg.connect(args.dsn) as conn:
            if conn.info.dbname != args.confirm_database:
                print("refused: --confirm-database is not the connected database", file=sys.stderr)
                return 2
            conn.read_only = True
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            found = listing(conn)
    except NotRestored as exc:
        print(f"refused: this database has {exc}", file=sys.stderr)
        return 2
    except (psycopg.OperationalError, psycopg.errors.UndefinedColumn) as exc:
        print(f"refused: {type(exc).__name__}", file=sys.stderr)
        return 2
    print(text(found))
    return 0


if __name__ == "__main__":
    sys.exit(main())
