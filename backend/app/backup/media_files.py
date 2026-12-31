"""After a restore: which files named by the database are missing from the bucket's listing?

    python -m app.backup.media_files --dsn "host=... port=... dbname=... user=..." --confirm-database NAME
        --media-base https://... --listing FILE [--invoice-listing FILE]

Reads the database in one read-only snapshot, and the listings from files with one object key per line, made with a
storage tool: it opens no connection to a bucket and needs no storage access. --media-base is the address that the
stored URLs begin with (HYPERCHAT_R2_PUBLIC_BASE_URL). --invoice-listing: the separate bucket of agency invoices.
A listing says that a file exists, never that its bytes are right. The platform library is only checked where a slot or
a donation names a file; files that no row names are only counted.
Output: one JSON object. "names": how many names each column gave. "missing": each file and the columns naming it;
"missing_unpaid": files that only donations name which are pending or failed (a pending one can still become paid: run
this again after the payments are reconciled). "elsewhere": by column, URLs that are not a file of this bucket.
"invoices_rejected": invoices whose document is not looked for. It has object keys (ids and names): keep it private.
Exit 0: every named file is listed, unpaid donations apart; 1: some are missing or elsewhere, invoices were not checked,
or the database names no file at all; 2: refused.
"""

import argparse
import json
import sys
from pathlib import Path

import psycopg

from app.backup.databases import identity
from app.backup.links import absent
from app.backup.sessions import NotRestored
from app.storage.r2 import NotPlayable, playable_key

# column: (table, the migration that made it, "url" | "key" | "invoice", the query: the name, may it be missing)
REFERENCES = {
    **{f"donations.{column}": ("donations", "0004", "url",
                              f"SELECT {column}, payment_status IN ('pending', 'failed') FROM public.donations")
       for column in ("voice_message_url", "hypersound_url", "media_url", "tts_audio_url")},
    **{f"streamers.{column}": ("streamers", "0003", "url", f"SELECT {column}, false FROM public.streamers")
       for column in ("brand_logo_url", "background_url")},
    **{f"{table}.{column}": (table, "0003", column[-3:], f"SELECT {column}, false FROM public.{table}")
       for table in ("platform_soundboard_slots", "streamer_soundboard_slots")
       for column in ("audio_url", "image_url", "audio_key", "image_key")},
    "creator_image_uploads.variants": ("creator_image_uploads", "0039", "key", """
        SELECT v ->> 'key', false FROM public.creator_image_uploads, jsonb_array_elements(variants) v
        WHERE state = 'ready'"""),
    "agency_profiles.logo_variants": ("agency_profiles", "0119", "key", """
        SELECT v ->> 'key', false FROM public.agency_profiles, jsonb_array_elements(logo_variants) v"""),
    "agency_invoices.document_id": ("agency_invoices", "0074", "invoice", """
        SELECT CASE document_state WHEN 'clean' THEN 'agency-invoices/' WHEN 'rejected' THEN NULL
                                   ELSE 'agency-invoices-quarantine/' END || agency_id || '/' || document_id || '.pdf',
               false
        FROM public.agency_invoices"""),
}


class BadListing(Exception):
    """str() is a reason that names no key."""


def read_listing(path: str) -> set[str]:
    keys = {line for line in Path(path).read_text(encoding="utf-8").splitlines() if line}
    if not keys:
        raise BadListing("a listing is empty")
    return keys


def references(conn: psycopg.Connection) -> tuple[dict[str, list[tuple]], dict[str, str]]:
    """({column: [(name, may it be missing)]}, {absent table: migration}); the caller makes the snapshot. The name
    is None only for a rejected invoice."""
    gone = absent(conn, {table: since for table, since, _, _ in REFERENCES.values()})
    return {why: [r for r in conn.execute(query) if r[0] or kind == "invoice"]
            for why, (table, _, kind, query) in REFERENCES.items() if table not in gone}, gone


def compare(named: dict[str, list[tuple]], base: str, media: set[str], invoices: set[str] | None) -> dict:
    missing: dict[str, set[str]] = {}
    elsewhere: dict[str, int] = {}
    files: set[str] = set()
    needed: set[str] = set()  # named by something else than an unpaid donation
    unchecked = rejected = 0
    for why, values in named.items():
        kind = REFERENCES[why][2]
        for value, unpaid in values:
            if value is None:
                rejected += 1
                continue
            if kind == "invoice" and invoices is None:
                unchecked += 1
                continue
            try:
                key = playable_key(value, base) if kind == "url" else value
            except NotPlayable:
                elsewhere[why] = elsewhere.get(why, 0) + 1
                continue
            files.add(key)
            if not unpaid:
                needed.add(key)
            if key not in (invoices if kind == "invoice" else media):
                missing.setdefault(key, set()).add(why)
    listed = media | (invoices or set())
    lost, unpaid_only = ([{"key": k, "why": sorted(missing[k])} for k in sorted(keys)]
                         for keys in (missing.keys() & needed, missing.keys() - needed))
    return {"named": len(files), "names": {why: sum(v is not None for v, _ in values) for why, values in named.items()},
            "missing": lost, "missing_unpaid": unpaid_only, "elsewhere": elsewhere, "invoices_not_checked": unchecked,
            "invoices_rejected": rejected, "listed": len(listed), "listed_not_named": len(listed - files),
            "ok": bool(files) and not (lost or elsewhere or unchecked)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.backup.media_files", description=__doc__.splitlines()[0])
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--confirm-database", required=True, help="the exact name of the database to read")
    parser.add_argument("--media-base", required=True)
    parser.add_argument("--listing", required=True)
    parser.add_argument("--invoice-listing")
    args = parser.parse_args(argv)
    try:
        media = read_listing(args.listing)
        invoices = read_listing(args.invoice_listing) if args.invoice_listing else None
        base = args.media_base.rstrip("/")
        if not base.startswith("https://"):
            raise BadListing("--media-base is not an https address")
        with psycopg.connect(args.dsn) as conn:
            if conn.info.dbname != args.confirm_database:
                raise BadListing("--confirm-database is not the connected database")
            conn.read_only = True
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            named, gone = references(conn)
            database = identity(conn)
    except NotRestored as exc:
        print(f"refused: this database has {exc}", file=sys.stderr)
        return 2
    except BadListing as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except (OSError, UnicodeDecodeError, psycopg.Error) as exc:
        print(f"refused: {type(exc).__name__}", file=sys.stderr)
        return 2
    result = {**compare(named, base, media, invoices), "database": database, "absent": gone}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
