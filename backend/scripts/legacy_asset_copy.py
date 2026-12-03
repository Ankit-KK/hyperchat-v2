#!/usr/bin/env python3
"""Legacy creator asset copy tooling (D-M2b, checklist CRE-8, T17): plan and stage, never against live storage.

    python -B backend/scripts/legacy_asset_copy.py --inventory inventory.csv --source-dir <legacy checkout> \\
        --r2-base https://media.example.test --source-label "<repo>@<commit>" --plan plan.csv --sql review.sql \\
        [--copy-to <local staging directory>]

Implements steps 1-3 and 5 of docs/operations/legacy-asset-migration-plan.md section 4 offline:
  1. For every `legacy_frontend_path` cell of the inventory CSV (deploy/tools/legacy_asset_inventory.py), read the file
     `<source-dir>/assets/streamers/<slug>/<file>` (the O-1 copy of the legacy frontend's files, on local disk). A
     missing file is reported (`missing`) and that cell is skipped.
  2. Hash it (sha256), sniff its type from the bytes, and report it against D-M2c (JPEG/PNG/WebP; logo <= 1 MB,
     background <= 3 MB): outside them is `o6_review` (skipped, owner input O-6). A file whose bytes are not a known
     image, or whose extension disagrees with its bytes, STOPS ITS CREATOR: none of that creator's cells is planned.
  3. The target key is `creator-assets/<streamer id>/<logo|background>/<sha256>.<ext>` and the new value
     `<r2 base>/<key>`. Dry run (the default) writes nothing but the plan CSV and the SQL file. `--copy-to` writes the
     planned objects into a LOCAL directory only (a staging copy or a test fixture); an existing object with the same
     bytes is kept, one with other bytes stops the run before anything is written. There is no R2, S3 or network code
     in this tool: the real upload is a separate step approved per window (O-4) and is not implemented here.
  5. The SQL file holds one transaction per creator for review (plan section 4 step 5): the audit INSERT into
     public.streamer_asset_migrations (created by the O-4 migration, not yet written) and an UPDATE guarded on the old
     value that raises unless exactly one row changed. The tool never connects to a database and never runs the SQL.

The plan CSV holds full values (keep it outside the repository); stdout gets counts and 8-character id prefixes only.
"""

import argparse
import csv
import hashlib
import re
import sys
import uuid
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

TARGET_PREFIX = "creator-assets"
KIND = {"brand_logo_url": "logo", "background_url": "background"}
LEGACY_PATH = re.compile(r"^/assets/streamers/(?P<slug>[A-Za-z0-9_.-]+)/(?P<file>[A-Za-z0-9_.-]+\.(?P<ext>[A-Za-z0-9]+))\Z")
# D-M2c reporting thresholds for legacy files (plan section 0): JPEG/PNG/WebP, logo <= 1 MB, background <= 3 MB
MAX_BYTES = {"logo": 1 * 1024 * 1024, "background": 3 * 1024 * 1024}
ALLOWED_TYPES = ("image/jpeg", "image/png", "image/webp")
EXT_TYPE = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif"}
CANONICAL_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
PLAN_FIELDS = ("streamer_id", "streamer_slug", "column", "old_value", "status", "bytes", "sha256", "content_type",
               "r2_key", "new_value", "note")
LIVE_TARGET = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]+:(?![\\/])")  # a scheme target (s3:, r2:, https:); C:\ is local


def sniff_image(data: bytes) -> str | None:
    """backend/app/uploads/media.py sniff_image, copied so the tool runs alone (a test pins the two equal)."""
    if len(data) >= 4 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 33 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return "image/png"
    if len(data) >= 14 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if (len(data) >= 20 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
            and data[12:16] in (b"VP8 ", b"VP8L", b"VP8X")
            and int.from_bytes(data[4:8], "little") + 8 == len(data)):
        return "image/webp"
    return None


def check_base(base: str) -> str:
    parts = urlsplit(base)
    if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment or "'" in base:
        raise ValueError("--r2-base must be a plain https URL")
    return base.rstrip("/")


def check_copy_target(target: str) -> Path:
    """A local directory only: a URL or scheme target (s3:, r2:, https://) is refused, never interpreted."""
    if LIVE_TARGET.match(target) or "://" in target:
        raise ValueError("--copy-to must be a local directory, never a URL or bucket")
    return Path(target)


def source_file(source_dir: Path, value: str) -> Path | None:
    """The legacy file under source_dir, or None for a path that would leave it ('..', a link pointing outside)."""
    m = LEGACY_PATH.match(value)
    if m is None or m.group("slug") in (".", ".."):
        return None
    root = source_dir.resolve()
    path = (root / "assets" / "streamers" / m.group("slug") / m.group("file")).resolve()
    return path if path.is_relative_to(root) else None


def plan_cell(row: dict, source_dir: Path, base: str) -> dict:
    """One plan record for an inventory row (any class); status says what happens to it."""
    out = {f: "" for f in PLAN_FIELDS}
    out.update(streamer_id=row["streamer_id"], streamer_slug=row["streamer_slug"], column=row["column"],
               old_value=row["value"])
    if row["class"] != "legacy_frontend_path":
        return {**out, "status": "not_legacy", "note": row["class"]}
    try:
        sid = str(uuid.UUID(row["streamer_id"]))
        kind = KIND[row["column"]]
    except (ValueError, KeyError):
        return {**out, "status": "bad_row", "note": "streamer_id or column"}
    path = source_file(source_dir, row["value"])
    if path is None:
        return {**out, "status": "bad_row", "note": "not a legacy path inside the source directory"}
    if not path.is_file():
        return {**out, "status": "missing"}
    data = path.read_bytes()
    sniffed = sniff_image(data)
    ext = LEGACY_PATH.match(row["value"]).group("ext").lower()
    out.update(streamer_id=sid, bytes=str(len(data)), sha256=hashlib.sha256(data).hexdigest(),
               content_type=sniffed or "")
    if sniffed is None:
        return {**out, "status": "stop", "note": "not a recognised image"}
    if EXT_TYPE.get(ext) != sniffed:
        return {**out, "status": "stop", "note": f"extension .{ext} but the bytes are {sniffed}"}
    if sniffed not in ALLOWED_TYPES or len(data) > MAX_BYTES[kind]:
        return {**out, "status": "o6_review", "note": f"outside D-M2c ({sniffed}, {len(data)} bytes)"}
    key = f"{TARGET_PREFIX}/{sid}/{kind}/{out['sha256']}.{CANONICAL_EXT[sniffed]}"
    return {**out, "status": "planned", "r2_key": key, "new_value": f"{base}/{key}"}


def build_plan(rows: list[dict], source_dir: Path, base: str) -> list[dict]:
    plan = [plan_cell(r, source_dir, base) for r in rows]
    stopped = {p["streamer_id"] for p in plan if p["status"] in ("stop", "bad_row")}
    for p in plan:  # a stop on one cell stops its whole creator (plan section 4 step 3)
        if p["status"] == "planned" and p["streamer_id"] in stopped:
            p.update(status="creator_stopped", note="another cell of this creator stopped")
    return plan


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def review_sql(plan: list[dict], source_label: str) -> str:
    """One transaction per creator with planned cells; each UPDATE raises unless exactly one row changed."""
    by_creator: dict[str, list[dict]] = {}
    for p in plan:
        if p["status"] == "planned":
            by_creator.setdefault(p["streamer_id"], []).append(p)
    out = ["-- Review only (plan section 4 step 5). Needs the O-4 migration (public.streamer_asset_migrations) and",
           "-- the O-7 role. Run each creator's block only after its objects are verified (plan section 5, V-2).",
           "\\set ON_ERROR_STOP on", ""]
    for sid, cells in by_creator.items():
        out += [f"-- creator {sid[:8]}", "BEGIN;"]
        for p in cells:
            col = p["column"]
            if col not in KIND:  # an identifier spliced into SQL: only the two fixed column names
                raise ValueError(col)
            out += ["INSERT INTO public.streamer_asset_migrations (streamer_id, column_name, old_value, new_value, "
                    "r2_key, sha256, content_type, bytes, source)",
                    f"VALUES ({_lit(sid)}, {_lit(col)}, {_lit(p['old_value'])}, {_lit(p['new_value'])}, "
                    f"{_lit(p['r2_key'])}, {_lit(p['sha256'])}, {_lit(p['content_type'])}, {int(p['bytes'])}, "
                    f"{_lit(source_label)});",
                    "DO $$ DECLARE n bigint; BEGIN",
                    f"    UPDATE public.streamers SET {col} = {_lit(p['new_value'])}, updated_at = now()",
                    f"     WHERE id = {_lit(sid)} AND {col} = {_lit(p['old_value'])};",
                    "    GET DIAGNOSTICS n = ROW_COUNT;",
                    "    IF n <> 1 THEN RAISE EXCEPTION 'value changed since the inventory: % row(s)', n; END IF;",
                    "END $$;"]
        out += ["COMMIT;", ""]
    return "\n".join(out)


def stage(plan: list[dict], source_dir: Path, target: Path) -> int:
    """Copy planned objects into the LOCAL directory `target` at their keys; returns the number written. Every check
    runs before the first write: an object already there with other bytes, or a source changed since the plan, stops
    the run with nothing written. An object already there with the same bytes is kept (a re-run)."""
    todo = []
    for p in plan:
        if p["status"] != "planned":
            continue
        dest = target / p["r2_key"]
        data = source_file(source_dir, p["old_value"]).read_bytes()
        if hashlib.sha256(data).hexdigest() != p["sha256"]:
            raise RuntimeError(f"source changed during the run: creator {p['streamer_id'][:8]} {p['column']}")
        if dest.exists():
            if hashlib.sha256(dest.read_bytes()).hexdigest() != p["sha256"]:
                raise RuntimeError(f"existing object differs, nothing written: creator {p['streamer_id'][:8]}")
            continue
        todo.append((dest, data))
    for dest, data in todo:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    return len(todo)


def summary(plan: list[dict], written: int | None) -> str:
    counts = Counter(p["status"] for p in plan)
    lines = [f"cells: {len(plan)}  " + ", ".join(f"{s}={n}" for s, n in sorted(counts.items()))]
    lines.append("mode: dry run (nothing copied)" if written is None else f"mode: staged {written} object(s) locally")
    for p in plan:
        if p["status"] in ("stop", "bad_row", "missing", "o6_review"):
            lines.append(f"  review: {p['status']} streamer {p['streamer_id'][:8]} {p['column']}")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Plan and locally stage the legacy creator asset copy (D-M2b).")
    ap.add_argument("--inventory", required=True, help="CSV written by legacy_asset_inventory.py")
    ap.add_argument("--source-dir", required=True, help="local copy of the legacy files (contains assets/streamers/)")
    ap.add_argument("--r2-base", required=True, help="the media base URL the new values use (text only)")
    ap.add_argument("--source-label", required=True, help="O-1 source recorded in the audit rows (repo@commit)")
    ap.add_argument("--plan", required=True, help="output plan CSV (full values: keep it outside the repository)")
    ap.add_argument("--sql", required=True, help="output SQL file for review (never executed by this tool)")
    ap.add_argument("--copy-to", help="LOCAL directory to stage the objects in; omit for a dry run")
    args = ap.parse_args(argv)
    try:
        base = check_base(args.r2_base)
        target = check_copy_target(args.copy_to) if args.copy_to else None
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    source_dir = Path(args.source_dir)
    if not source_dir.is_dir():
        print("--source-dir is not a directory", file=sys.stderr)
        return 2
    with open(args.inventory, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    plan = build_plan(rows, source_dir, base)
    with open(args.plan, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=PLAN_FIELDS)
        w.writeheader()
        w.writerows(plan)
    Path(args.sql).write_text(review_sql(plan, args.source_label), encoding="utf-8")
    try:
        written = stage(plan, source_dir, target) if target is not None else None
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    print(summary(plan, written))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
