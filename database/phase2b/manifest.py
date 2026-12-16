"""Phase 2B venue manifest: the sha256 of each head's two catalog captures (<head>.json and <head>.cat.json).

    python database/phase2b/manifest.py --captures <dir> --out <file>       # write a venue's manifest
    python database/phase2b/manifest.py --captures <dir> --check <file>     # fail unless the captures reproduce <file>

The verifier report (<head>.verify.json) is NOT in the manifest: it carries verify.py's own component texts, which change
when Phase 2B closes, while the catalog itself does not. A manifest is per head: a later migration alone adds a head
and leaves the committed ones valid. A new role in deploy/postgres/roles.sql does not: that file runs before the first
head and <head>.cat.json lists every role, so every digest of that file changes and the manifest must be captured again
(0099's hyperchat_settle). --check compares every head the committed file names (a head it lacks is listed, not failed).

Phase 2B closes only when two independent venues agree (owner 2026-12-14): the committed venue-A manifest (GitHub-hosted
runner) must equal the committed venue-C manifest (disposable OCI VM) head for head before I10_BASELINE_CONFIRMED may
be True (backend/tests/payments/test_phase2b_gate.py enforces it).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sys

EVIDENCE = pathlib.Path(__file__).resolve().parent / "evidence"
VENUE_A = EVIDENCE / "venue-a-github-pg17.manifest.json"
VENUE_C = EVIDENCE / "venue-c-oci-pg17.manifest.json"
FILES = (("json", "{h}.json"), ("cat", "{h}.cat.json"))


def build(captures: pathlib.Path) -> dict:
    heads = sorted(p.name[:-len(".cat.json")] for p in captures.glob("*.cat.json"))
    if not heads:
        raise SystemExit(f"no captures in {captures}")
    return {"files": [f for _, f in FILES], "heads": {
        h: {k: hashlib.sha256((captures / f.format(h=h)).read_bytes()).hexdigest() for k, f in FILES} for h in heads}}


def mismatches(committed: dict, fresh: dict) -> list[str]:
    """Every head of `committed` must be reproduced exactly by `fresh`."""
    out = []
    for h, want in committed["heads"].items():
        got = fresh["heads"].get(h)
        if got is None:
            out.append(f"{h}: not captured")
        elif got != want:
            out.append(f"{h}: {got} != committed {want}")
    return out


def gate(confirmed: bool, skipped, heads, venue_a: pathlib.Path = VENUE_A, venue_c: pathlib.Path = VENUE_C) -> list:
    """Why Phase 2B may NOT be closed. Closing = I10_BASELINE_CONFIRMED True or SKIPPED_COMPARISONS emptied; it needs
    the committed venue-C manifest to equal venue A's for every registered head. Empty while nothing is closed."""
    if not confirmed and skipped:
        return []
    if not venue_c.exists():
        return [f"{venue_c.name} is not committed: the second venue has not reproduced venue A"]
    a, c = (json.loads(p.read_text(encoding="utf-8")) for p in (venue_a, venue_c))
    out = [f"venue A lacks head {h}" for h in heads if h not in a["heads"]]
    out += [f"venue C {m}" for m in mismatches(a, c)]
    out += [f"venue C has head {h} that venue A lacks" for h in sorted(set(c["heads"]) - set(a["heads"]))]
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--captures", required=True)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--out")
    g.add_argument("--check")
    a = ap.parse_args(argv)
    fresh = build(pathlib.Path(a.captures))
    if a.out:
        pathlib.Path(a.out).write_text(json.dumps(fresh, indent=1, sort_keys=True) + "\n", encoding="utf-8",
                                       newline="\n")
        print(f"{a.out}: {len(fresh['heads'])} heads")
        return 0
    committed = json.loads(pathlib.Path(a.check).read_text(encoding="utf-8"))
    bad = mismatches(committed, fresh)
    extra = sorted(set(fresh["heads"]) - set(committed["heads"]))
    for b in bad:
        print(f"MANIFEST {b}")
    print(f"{len(committed['heads'])} committed heads checked, {len(bad)} mismatch(es); "
          f"heads not in {pathlib.Path(a.check).name}: {extra or 'none'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
