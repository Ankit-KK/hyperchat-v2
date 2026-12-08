"""E7 media backup, the part that needs no owner decision (MB-1..MB-7, 2026-12-05; design: docs/media-backup.md).

Two things only, and nothing here reads or writes a bucket:

* build_manifest: the media manifest of ONE database set. It is named like the set and records the set's dump SHA-256
  and Alembic version (MB requirement 2), every required object key with why it is required, and for each object found
  at the source its SHA-256, size and metadata. A required key that was not found is listed as missing.
* the media status (MB requirement 1): a small plaintext JSON file in the media state directory (root-only, no media
  bytes), written from a manifest, and the `status` command that reads it. "restorable" is true only when nothing
  required is missing AND the status describes the newest complete local database set with the same dump hash.
  Anything else (no status, unreadable, written for another set or dump, missing > 0) is never reported restorable.
  An upload marker (offsite COMPLETE.json) means "upload finished", never "restorable".

    python -m app.backup.media status --env dev        exit 0 restorable, 3 incomplete (missing media), 2 no valid status

Which keys are required (references parsed from the dump, paid donations only, library listing) and the fetch / upload
belong to the backup run, designed in docs/media-backup.md and not built here.
"""

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from app.backup.offsite import DATABASES, LOCAL_DIRS, Refused, _private_dir, _write_atomically
from app.backup.sets import BackupSet, SetError, complete_sets, load

STATE_ROOT = "/var/lib/hyperchat-media-backup"  # its own StateDirectory: media sets share the DB sets' names
STATUS_FILE = "status.json"
FORMAT = 1
MISSING_LISTED = 200  # keys named in the status file; the count is always exact
# A stored object key: segments of [A-Za-z0-9._-], no empty, "." or ".." segment, no leading slash, no query
_KEY = re.compile(r"^(?!.*(?:^|/)\.{1,2}(?:/|$))[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*\Z")
_SHA = re.compile(r"^[0-9a-f]{64}\Z")
EXIT_RESTORABLE, EXIT_NO_STATUS, EXIT_INCOMPLETE = 0, 2, 3


def _key(k: object) -> str:
    if not isinstance(k, str) or len(k) > 1024 or not _KEY.match(k):
        raise ValueError("bad_object_key")
    return k


def build_manifest(bset: BackupSet, required: dict[str, str], found: dict[str, dict]) -> dict:
    """The manifest of `bset` (a set sets.load verified). required: key -> why (e.g. "donations.voice_message_url");
    found: key -> {"sha256", "size", optional "content_type", "cache_control", "metadata"} for each required key read
    at the source. A found key that is not required is refused (the run selects first, then fetches)."""
    for k, why in required.items():
        _key(k)
        if not isinstance(why, str) or not why:
            raise ValueError("bad_reason")
    objects = []
    for k in sorted(found):
        if k not in required:
            raise ValueError("unrequired_object")
        o = found[k]
        if not _SHA.match(str(o.get("sha256", ""))) or type(o.get("size")) is not int or o["size"] < 0:
            raise ValueError("bad_object_entry")
        objects.append({"key": k, "why": required[k], "sha256": o["sha256"], "size": o["size"],
                        **{f: o[f] for f in ("content_type", "cache_control", "metadata") if o.get(f) is not None}})
    missing = [{"key": k, "why": required[k]} for k in sorted(set(required) - set(found))]
    return {"format": FORMAT, "kind": "media", "set": bset.base, "database": bset.database,
            "environment": bset.environment, "dump_sha256": bset.manifest["dump"]["sha256"],
            "alembic_version": bset.manifest.get("alembic_version", ""),
            "required": len(required), "present": len(objects), "missing": missing, "objects": objects,
            "restorable": not missing}


def write_status(state_dir: str | Path, manifest: dict, *, now: datetime | None = None) -> dict:
    """Write the status of `manifest` atomically into the private state directory; returns what was written."""
    if manifest.get("format") != FORMAT or manifest.get("kind") != "media":
        raise ValueError("not_a_media_manifest")
    missing = manifest["missing"]
    status = {"format": FORMAT, "kind": "media-status", "set": manifest["set"], "database": manifest["database"],
              "environment": manifest["environment"], "dump_sha256": manifest["dump_sha256"],
              "alembic_version": manifest["alembic_version"], "required": manifest["required"],
              "present": manifest["present"], "missing": len(missing),
              "missing_keys": [m["key"] for m in missing[:MISSING_LISTED]],
              "complete": not missing and manifest["present"] == manifest["required"],
              "written_at": (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")}
    _write_atomically(_private_dir(Path(state_dir)) / STATUS_FILE,
                      (json.dumps(status, sort_keys=True) + "\n").encode("utf-8"))
    return status


def check(local_dir: str | Path, database: str, state_dir: str | Path) -> tuple[int, dict]:
    """(exit code, result) for the newest complete local database set of `database`. Restorable only when the status
    names that set and its dump hash and nothing required is missing."""
    names = complete_sets(local_dir, database)
    if not names:
        return EXIT_NO_STATUS, {"ok": False, "restorable": False, "reason": "no_local_set"}
    try:
        bset = load(local_dir, names[0])
    except SetError as exc:
        return EXIT_NO_STATUS, {"ok": False, "restorable": False, "reason": f"local_set_invalid:{exc}"}
    path = Path(state_dir) / STATUS_FILE
    try:
        status = json.loads(path.read_text(encoding="utf-8")) if path.is_file() and not path.is_symlink() else None
    except (OSError, ValueError):
        status = None
    base = {"ok": False, "restorable": False, "set": bset.base}
    if not isinstance(status, dict) or status.get("format") != FORMAT or status.get("kind") != "media-status":
        return EXIT_NO_STATUS, {**base, "reason": "no_media_status"}
    if status.get("set") != bset.base or status.get("dump_sha256") != bset.manifest["dump"]["sha256"]:
        return EXIT_NO_STATUS, {**base, "reason": "status_not_for_newest_set", "status_set": status.get("set")}
    counts = {k: status.get(k) for k in ("required", "present", "missing")}
    if status.get("missing") != 0 or status.get("complete") is not True or counts["present"] != counts["required"]:
        return EXIT_INCOMPLETE, {**base, **counts, "reason": "media_missing",
                                 "missing_keys": status.get("missing_keys", [])}
    return EXIT_RESTORABLE, {**base, **counts, "ok": True, "restorable": True}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.backup.media", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    st = sub.add_parser("status", help="is the newest database set's media complete?")
    st.add_argument("--env", choices=sorted(DATABASES), required=True)
    args = parser.parse_args(argv)
    try:
        code, result = check(LOCAL_DIRS[args.env], DATABASES[args.env], Path(STATE_ROOT) / args.env)
    except (OSError, Refused) as exc:
        code, result = EXIT_NO_STATUS, {"ok": False, "restorable": False, "reason": str(exc) or type(exc).__name__}
    print(json.dumps(result))
    return code


if __name__ == "__main__":
    sys.exit(main())
