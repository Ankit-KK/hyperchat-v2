"""Phase 2B: a selected test run counts only when it ran tests and none failed, errored or was skipped.

    python database/phase2b/junit_check.py <junit.xml>
"""
import sys
import xml.etree.ElementTree as ET


def problems(path: str) -> list[str]:
    cases = list(ET.parse(path).getroot().iter("testcase"))
    out = [] if cases else [f"{path}: no test ran"]
    for c in cases:
        for kind in ("failure", "error", "skipped"):
            for e in c.iter(kind):
                out.append(f"{kind}: {c.get('classname')}::{c.get('name')}: {(e.get('message') or '')[:300]}")
    return out


if __name__ == "__main__":
    found = problems(sys.argv[1])
    for p in found:
        print(p)
    print(f"{sys.argv[1]}: {len(list(ET.parse(sys.argv[1]).getroot().iter('testcase')))} tests, {len(found)} problem(s)")
    sys.exit(1 if found else 0)
