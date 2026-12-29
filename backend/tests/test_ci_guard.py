"""The CI skip guard (tests/ci_guard.py): database skips fail, other skips pass, unusable reports fail closed."""

import re
from pathlib import Path

import pytest

from tests.ci_guard import DB_SKIP, FEE_TESTS, RESTORE_TESTS, every_test_ran, main, needs_0102

CASE = '<testcase classname="tests.x" name="test_{n}">{body}</testcase>'


def report(tmp_path, *bodies) -> str:
    cases = "".join(CASE.format(n=i, body=b) for i, b in enumerate(bodies))
    path = tmp_path / "junit.xml"
    path.write_text(f'<testsuites><testsuite name="pytest">{cases}</testsuite></testsuites>', encoding="utf-8")
    return str(path)


def skip(message: str) -> str:
    return f'<skipped type="pytest.skip" message="{message}">tests/x.py:1: {message}</skipped>'


def test_database_skips_fail(tmp_path):
    for reason in ("HYPERCHAT_TEST_AUTH_DB not set", "HYPERCHAT_TEST_MIGRATION_DSN not set",
                   "HYPERCHAT_TEST_VERIFY_ADMIN not set", "HYPERCHAT_TEST_ROLE_DB not set",
                   "needs the throwaway CI PostgreSQL (HYPERCHAT_CI_DB_SETUP=1)",
                   # the backup / restore tests' own texts (tests/backup): CI installs matching tools (pgdg-install.sh)
                   "needs PostgreSQL 17 client tools matching the test server, and flock",
                   "no PostgreSQL 15 binaries matching the test server",
                   "needs a POSIX bash", "needs bash and flock (Linux)", "needs owners and modes of a POSIX file system"):
        assert main([report(tmp_path, "", skip(reason))]) == 1, reason


def test_other_skips_and_passes_are_fine(tmp_path):
    assert main([report(tmp_path, "", skip("needs gpg"), skip("Unix sockets"))]) == 0
    by_design = ("DB-X: runs only with HYPERCHAT_TEST_EXCLUSIVE_CLUSTER=1 on X15 / X17 (A7a / A7b)",
                 "finding assertions passed; exit 3 needs the activated I10 baseline (A5c)")
    assert main([report(tmp_path, "", *map(skip, by_design))]) == 0
    xfail = '<skipped type="pytest.xfail" message="requires_db finding">x</skipped>'  # an xfail, not a skip
    assert main([report(tmp_path, "", xfail)]) == 0


def test_unusable_reports_fail_closed(tmp_path):
    assert main([str(tmp_path / "missing.xml")]) == 1
    assert main([report(tmp_path)]) == 1  # no test cases at all
    (tmp_path / "bad.xml").write_text("<testsuites", encoding="utf-8")
    assert main([str(tmp_path / "bad.xml")]) == 1
    assert main([]) == 2


def test_the_guard_matches_the_backup_tests_own_skip_texts():
    """A reworded skip in a backup or restore test must not slip past the guard (the tools are required in CI)."""
    backup = Path(__file__).resolve().parent / "backup"
    texts = [m for f in ("test_backup_schemas.py", "test_restore_check.py", "test_pg15_historical_restore.py",
                       "../audio/test_transcription_restore_db.py")
             for m in re.findall(r'pytest\.skip\(f"([^"]*PostgreSQL[^"]*)"\)', (backup / f).read_text(encoding="utf-8"))]
    assert len(texts) == 4
    for text in texts:
        assert DB_SKIP.search(text.replace("{major}", "17")), text


def test_every_test_of_the_restore_tools_must_have_run_and_is_named(tmp_path, capsys):
    """Whatever the reason of a skip. Each skip text for a system without the means is known to the guard too."""
    tests = tmp_path / "backend/tests"
    tests.mkdir(parents=True)
    first, second = (f"tests.{file.removesuffix('.py')}" for file in RESTORE_TESTS)
    (tests / RESTORE_TESTS[0]).write_text("def test_a(x): ...\n")
    (tests / RESTORE_TESTS[1]).write_text("def test_b(): ...\n")
    junit = tmp_path / "junit.xml"
    for body, name, code in (("", "test_b", 0), (skip("no shellcheck here"), "test_b", 1), ("", "test_c", 1)):
        junit.write_text(f'<testsuites><testcase classname="{first}" name="test_a[1]"/><testcase classname="{second}" name="{name}">{body}</testcase></testsuites>')
        assert every_test_ran("restore tools", RESTORE_TESTS, [str(junit)], tmp_path) == code
        out = capsys.readouterr().out
        assert "restore tools, ran: test_deploy_restore_services::test_a[1]" in out and ("::error::" in out) == bool(code)
    here = Path(__file__).resolve().parent
    texts = [t for file in RESTORE_TESTS for t in re.findall(r'skipif\(.*reason="([^"]*)"\)', (here / file).read_text(encoding="utf-8"))]
    assert len(texts) == 2 and all(DB_SKIP.search(t) for t in texts)


ROUTE, TOOL = "tests.payments.test_ledger_fee_rates_routes_db", "tests.test_deploy_fee_protections"


@pytest.mark.parametrize("cases, code", [
    ([(ROUTE, "test_a", ""), (ROUTE, "test_b[x]", ""), (ROUTE, "test_b[y]", ""), (TOOL, "test_c", "")], 0),
    ([(ROUTE, "test_a", ""), (ROUTE, "test_b[x]", ""), (ROUTE, "test_b[y]", skip("why")), (TOOL, "test_c", "")], 1),
    ([(ROUTE, "test_a", ""), (TOOL, "test_c", "")], 1),  # test_b never ran
    ([(ROUTE, "test_a", ""), (ROUTE, "test_b", "")], 1),  # the other file never ran
    ([], 1),
])
def test_once_0102_is_in_the_tree_every_fee_route_test_must_have_run(tmp_path, capsys, cases, code):
    tests, versions = tmp_path / "backend/tests", tmp_path / "database/migrations/versions"
    (tests / "payments").mkdir(parents=True)
    (tests / FEE_TESTS[0]).write_text("def test_a(): ...\ndef test_b(x): ...\ndef helper(): ...\n")
    (tests / FEE_TESTS[1]).write_text("def test_c(): ...\n")
    rows = "".join(f'<testcase classname="{f}" name="{n}">{b}</testcase>' for f, n, b in cases)
    junit = tmp_path / "junit.xml"
    junit.write_text(f'<testsuites><testcase classname="tests.x" name="test_a"/>{rows}</testsuites>')
    assert needs_0102([str(junit)], tmp_path) == 0  # no 0102 yet: they may skip, and the log says so
    assert "no migration 0102" in capsys.readouterr().out
    versions.mkdir(parents=True)
    (versions / "0102_x.py").write_text("")
    assert needs_0102([str(junit)], tmp_path) == code
    out = capsys.readouterr().out
    assert ("::error::" in out) == bool(code)
    assert [f"ran: {f.split('.')[-1]}::{n}" in out for f, n, _ in cases] == [not b for _, _, b in cases]
