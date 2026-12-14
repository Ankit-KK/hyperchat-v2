"""Phase 2B reconcile: derivation B (source) against capture A (pristine catalog), key by key, at every head.

    python database/phase2b/compare_i10.py --derivation database/phase2b/derived/i10-derivation-pg17.json \
        --captures <dir> --report <file.json>

Fails (exit 1) on ANY difference, on a head missing from either side, and on a verifier run at any head that reports
anything but the expected I10 state (no structural I10 problem; baseline_unverified only while verify.py says the
baseline is unconfirmed). Nothing is pinned here: a difference is explained in the evidence document and resolved in
the derivation, the verifier or a migration, never by accepting the observed value.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from app.payments import verify  # noqa: E402


def diff(a, b, path=""):
    """(path, derived, captured) for every differing leaf; dict keys present on one side only included."""
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                yield f"{path}/{k}", a.get(k, "<absent>"), b.get(k, "<absent>")
            else:
                yield from diff(a[k], b[k], f"{path}/{k}")
    elif a != b:
        yield path, a, b


def expected_i10(findings) -> str | None:
    """None when the verifier's I10 output is what verify.py's own state says it must be, else the reason."""
    problems = [f["detail"].get("problem") for f in findings]
    unconfirmed = not verify.I10_BASELINE_CONFIRMED or bool(verify.SKIPPED_COMPARISONS)
    if unconfirmed:
        return None if problems == ["baseline_unverified"] else f"I10 problems {problems} (expected only " \
                                                                 "baseline_unverified while unconfirmed)"
    return None if not problems else f"I10 problems {problems} (expected none: the baseline is confirmed)"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--derivation", required=True)
    ap.add_argument("--captures", required=True)
    ap.add_argument("--report", required=True)
    a = ap.parse_args(argv)
    derived = json.loads(pathlib.Path(a.derivation).read_text(encoding="utf-8"))
    cap_dir = pathlib.Path(a.captures)
    heads = list(verify.EXPECTED_HEADS)
    problems, per_head = [], {}
    if list(derived["heads"]) != heads:
        problems.append(f"derivation heads {list(derived['heads'])[:3]}... differ from verify.EXPECTED_HEADS")
    for h in heads:
        cap_file, ver_file = cap_dir / f"{h}.json", cap_dir / f"{h}.verify.json"
        if h not in derived["heads"] or not cap_file.exists() or not ver_file.exists():
            problems.append(f"{h}: missing derivation, capture or verifier report")
            continue
        d = list(diff(derived["heads"][h], json.loads(cap_file.read_text(encoding="utf-8"))))
        v = json.loads(ver_file.read_text(encoding="utf-8"))
        bad = expected_i10(v["i10"])
        per_head[h] = {"differences": [{"path": p, "derived": x, "captured": y} for p, x, y in d],
                       "verifier_status": v["status"], "verifier_i10": [f["detail"].get("problem") for f in v["i10"]],
                       "verifier_other_findings": len(v["other_findings"]), "verifier_problem": bad}
        problems += [f"{h}{p}: derived {x!r} captured {y!r}" for p, x, y in d]
        if bad:
            problems.append(f"{h}: verifier: {bad}")
        if v["other_findings"]:
            problems.append(f"{h}: verifier: {len(v['other_findings'])} non-I10 findings on a pristine database")
        if v["database_head"] != h:
            problems.append(f"{h}: the verifier read head {v['database_head']}")
    report = {"heads": len(per_head), "problems": problems, "per_head": per_head,
              "i10_baseline_confirmed": verify.I10_BASELINE_CONFIRMED,
              "skipped_comparisons": list(verify.SKIPPED_COMPARISONS)}
    pathlib.Path(a.report).write_text(json.dumps(report, indent=1, sort_keys=True, default=str) + "\n",
                                      encoding="utf-8", newline="\n")
    for p in problems[:400]:
        print("DIFF", p)
    print(f"{len(per_head)} heads compared; {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
