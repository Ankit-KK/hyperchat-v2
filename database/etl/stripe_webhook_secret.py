"""Provision, promote or retire a Stripe webhook signing secret in the database (migration 0058, modelled on 0052).

The secret lives only in public.stripe_webhook_secrets, which only the owner can read. Every change writes a
payment_security_events row through the table's audit trigger: who, account, slot and an 8-hex fingerprint, never
the value. Run as root by the owner, with the migration DSN (the migrator, acting as hyperchat_owner).
* The secret comes from a no-echo prompt, or from a file only its owner can read (--secret-file, mode 0600 or
  stricter). Never from argv or the environment.
* Output is the account, the slot and the fingerprint only.
* --database must name current_database(), so a DSN pointing at the wrong database refuses.

Rotation (overlap): roll the secret in the Stripe dashboard with a delayed expiry (Stripe then sends one v1 per active
secret), `set --slot next` with the new one, watch webhooks verify, then `promote` (the old current row is deleted, next becomes current). `retire` stops a slot verifying.

    HYPERCHAT_MIGRATION_DSN=... python -m etl.stripe_webhook_secret set --database hyperchat_dev \
        --account stripe --slot current --environment test --operator <name> [--secret-file <path>]
    ... promote --database hyperchat_dev --account stripe --operator <name>
    ... retire  --database hyperchat_dev --account stripe --slot next --operator <name>
"""

import argparse
import getpass
import hashlib
import os
import re
import stat
import sys

import psycopg

ACCOUNTS = ("stripe",)  # app.payments.stripe.ACCOUNT (the table's CHECK)
SECRET = re.compile(r"^whsec_[!-~]{16,500}\Z")  # migration 0058's CHECK (whsec_ + printable ASCII, 22-506 chars)


class Refused(Exception):
    pass


def fingerprint(secret: str) -> str:
    """The audit's 8-hex prefix of sha256(secret): tells versions apart, reveals nothing usable."""
    return hashlib.sha256(secret.encode()).hexdigest()[:8]


def read_secret(path: str | None, prompt=None) -> str:
    """The secret from a no-echo prompt, or from a file nobody but its owner can read: whsec_ then 16-500 printable
    ASCII characters (the table's CHECK)."""
    if path is None:
        secret = (prompt or getpass.getpass)("Stripe webhook signing secret (whsec_...): ")  # looked up at call time
    else:
        st = os.stat(path)
        if os.name == "posix" and (st.st_mode & (stat.S_IRWXG | stat.S_IRWXO) or st.st_uid != os.geteuid()):
            raise Refused("the secret file must be owned by this user and mode 0600 or stricter")
        with open(path, encoding="utf-8") as f:
            secret = f.read()
    secret = secret.strip()
    if not SECRET.match(secret):
        raise Refused("the webhook secret must be whsec_ followed by 16-500 printable characters")
    return secret


def run(conn, args, secret: str | None = None) -> str:
    """One change, in one transaction, as hyperchat_owner. Returns the line to print (never the value)."""
    with conn.transaction():
        conn.execute("SET LOCAL ROLE hyperchat_owner")
        (db,) = conn.execute("SELECT current_database()").fetchone()
        if db != args.database:
            raise Refused(f"connected to {db!r}, not {args.database!r}: nothing changed")
        conn.execute("SELECT set_config('hyperchat.operator', %s, true)", (args.operator,))
        if args.command == "set":
            row = conn.execute("SELECT retired_at IS NULL FROM public.stripe_webhook_secrets "
                               "WHERE account = %s AND slot = %s FOR UPDATE", (args.account, args.slot)).fetchone()
            if row is not None and row[0]:
                raise Refused(f"{args.account}/{args.slot} is active: retire it first (or provision next and promote)")
            if row is not None:  # a retired row is replaced (its deletion is audited)
                conn.execute("DELETE FROM public.stripe_webhook_secrets WHERE account = %s AND slot = %s",
                             (args.account, args.slot))
            conn.execute("INSERT INTO public.stripe_webhook_secrets (account, slot, secret, environment, created_by) "
                         "VALUES (%s, %s, %s, %s, %s)",
                         (args.account, args.slot, secret, args.environment, args.operator))
            return f"provisioned {args.account}/{args.slot} ({args.environment}), fingerprint {fingerprint(secret)}"
        if args.command == "promote":
            nxt = conn.execute("SELECT 1 FROM public.stripe_webhook_secrets WHERE account = %s AND slot = 'next' "
                               "AND retired_at IS NULL FOR UPDATE", (args.account,)).fetchone()
            if nxt is None:
                raise Refused(f"{args.account} has no active next secret to promote: nothing changed")
            conn.execute("DELETE FROM public.stripe_webhook_secrets WHERE account = %s AND slot = 'current'",
                         (args.account,))
            conn.execute("UPDATE public.stripe_webhook_secrets SET slot = 'current' "
                         "WHERE account = %s AND slot = 'next'", (args.account,))
            return f"promoted {args.account}/next to current"
        cur = conn.execute("UPDATE public.stripe_webhook_secrets SET retired_at = now() "
                           "WHERE account = %s AND slot = %s AND retired_at IS NULL", (args.account, args.slot))
        if cur.rowcount != 1:
            raise Refused(f"{args.account}/{args.slot} is not an active secret: nothing changed")
        return f"retired {args.account}/{args.slot}"


def operator_label(value: str) -> str:
    value = value.strip()
    if not 1 <= len(value) <= 128:
        raise argparse.ArgumentTypeError("an operator label of 1-128 characters")
    return value


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("set", "promote", "retire"):
        s = sub.add_parser(name)
        s.add_argument("--database", required=True, help="must equal current_database()")
        s.add_argument("--account", choices=ACCOUNTS, required=True)
        s.add_argument("--operator", required=True, type=operator_label)
        if name != "promote":
            s.add_argument("--slot", choices=("current", "next"), required=True)
        if name == "set":
            s.add_argument("--environment", choices=("test", "live"), required=True)
            s.add_argument("--secret-file", help="a file owned by this user, mode 0600 (default: a no-echo prompt)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        secret = read_secret(args.secret_file) if args.command == "set" else None
        dsn = os.environ["HYPERCHAT_MIGRATION_DSN"].replace("postgresql+psycopg://", "postgresql://", 1)  # as alembic
        with psycopg.connect(dsn) as conn:
            print(run(conn, args, secret))
    except Refused as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 2
    except psycopg.Error as exc:  # never echo the statement or its parameters (they hold the secret)
        print(f"Refused: database error {type(exc).__name__} ({exc.sqlstate}): nothing changed", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
