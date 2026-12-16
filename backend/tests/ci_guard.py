"""CI skip guard (audit T-8): fail when a database-backed test was SKIPPED for a missing database, so a misconfigured
integration job cannot pass green. Reads pytest --junitxml reports; fails closed on a missing, unreadable or empty one.
Also: once migration 0102 is in the tree, every test of the fee route must have run
(needs_0102), and is listed.

    python tests/ci_guard.py <junit.xml> [<junit.xml> ...]
"""

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

# Only the skip texts of a MISSING database: requires_db (tests/integration.py), database/tests' role and migration
# gates, the verifier's admin DSN (tests/payments/test_verify_db.py) and the db_only CI-PostgreSQL gates. By-design
# skips (e.g. the verifier's DB-X rows, HYPERCHAT_TEST_EXCLUSIVE_CLUSTER) are not a missing database.
DB_SKIP = re.compile(r"HYPERCHAT_TEST_(AUTH_DB|ROLE_DB|MIGRATION_DSN|VERIFY_ADMIN) not set"
                     r"|requires_db|throwaway CI PostgreSQL"
                     # the backup / restore tests without PostgreSQL tools matching the server (CI installs them with
                     # .github/scripts/pgdg-install.sh): tests/backup/test_backup_schemas.py, test_restore_check.py
                     r"|PostgreSQL [0-9]+ client tools matching the test server|no PostgreSQL [0-9]+ binaries matching")


def db_skips(path: str) -> list[str]:
    """Skipped test ids whose reason names a missing database. Raises ValueError on a report with no test cases."""
    cases = list(ET.parse(path).getroot().iter("testcase"))
    if not cases:
        raise ValueError(f"{path}: no test cases")
    found = []
    for case in cases:
        for skipped in case.iter("skipped"):
            if skipped.get("type") == "pytest.xfail":  # junit reports xfails as <skipped> too: not a skip
                continue
            reason = f"{skipped.get('message') or ''} {skipped.text or ''}"
            if DB_SKIP.search(reason):
                found.append(f"{case.get('classname')}::{case.get('name')}: {skipped.get('message')}")
    return found


# The fee route's tests and those of its deployment check: some need migration 0102 and are skipped without it.
FEE_TESTS = ("payments/test_ledger_fee_rates_routes_db.py", "test_deploy_fee_protections.py")


def needs_0102(paths: list[str], repo: Path = REPO) -> int:
    """A fee change can succeed only with migration 0102's protections. From the first tree that has 0102, every test of
    FEE_TESTS must have run: one that is missing or skipped fails here."""
    if not any((repo / "database/migrations/versions").glob("0102_*.py")):
        print("fee route: this tree has no migration 0102, so no fee change can succeed and those tests are skipped")
        return 0
    missing = {(Path(file).stem, test) for file in FEE_TESTS for test in re.findall(
        r"^def (test_\w+)", (repo / "backend/tests" / file).read_text(encoding="utf-8"), re.M)}
    files = {Path(file).stem for file in FEE_TESTS}
    ran, skipped = [], []
    for path in paths:
        for case in ET.parse(path).getroot().iter("testcase"):
            file, name = (case.get("classname") or "").split(".")[-1], case.get("name") or ""
            if file in files:
                missing.discard((file, name.split("[")[0]))
                (skipped if case.find("skipped") is not None else ran).append(f"{file}::{name}")
    for test in ran:
        print(f"fee route with 0102, ran: {test}")
    for test in (*(f"{file}::{name}" for file, name in sorted(missing)), *skipped):
        print(f"::error::fee route test did not run although this tree has migration 0102: {test}")
    print(f"fee route with 0102: {len(ran)} ran, {len(skipped)} skipped, {len(missing)} missing")
    return 1 if missing or skipped or not ran else 0


def main(paths: list[str]) -> int:
    if not paths:
        print("usage: ci_guard.py <junit.xml> ...", file=sys.stderr)
        return 2
    bad = []
    for path in paths:
        try:
            bad += db_skips(path)
        except (OSError, ET.ParseError, ValueError) as exc:
            print(f"::error::skip guard cannot read {path}: {exc}")
            return 1
    for line in bad:
        print(f"::error::database test skipped: {line}")
    print(f"skip guard: {len(bad)} database-backed test(s) skipped in {len(paths)} report(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]) or needs_0102(sys.argv[1:]))
