"""deploy/tools/check-fee-protections.sh (gate P-3): a release with the platform-fee route stops unless migration 0102's
protections are in the release (pre) and in the database (post). Fake releases under a fake root; psql is a fake, or the
real one pointed at the test database."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app.ledger.fee_rates import PROTECTIONS
from app.payments import verify
from tests.integration import PG_HOST, fixture_db, requires_db, target
from tests.payments.test_ledger_fee_rates_routes_db import before_0102, needs_0102

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "deploy" / "tools" / "check-fee-protections.sh"
ID = "0123456789ab"
ROOTS = {"dev": "opt/hyperchat", "prod": "opt/hyperchat-prod"}
GOOD_0102 = "SELECT 'step_up_required'::text; SELECT 'effective_too_far'::text"
posix = pytest.mark.skipif(shutil.which("bash") is None or os.name == "nt", reason="needs a POSIX bash")


def release(tmp_path, env="prod", *, route=True, query=PROTECTIONS, migrations=(GOOD_0102,)) -> Path:
    rel = tmp_path / "root" / ROOTS[env] / "releases" / ID
    (rel / "backend/app/ledger").mkdir(parents=True)
    (rel / "database/migrations/versions").mkdir(parents=True)
    (rel / "backend/app/main.py").write_text("")
    if route:
        (rel / "backend/app/ledger/fee_rates.py").write_text("async def set_creator_rate(): ...\n")
    if query is not None:
        (rel / "backend/app/ledger/fee_protections.sql").write_text(query)
    for n, text in enumerate(migrations):
        (rel / f"database/migrations/versions/0102_{n}.py").write_text(text)
    return rel


def check(tmp_path, *args, psql="false") -> tuple[int, str]:
    """(exit status, output). psql: the body of a fake psql (its standard input is the query)."""
    fake = tmp_path / "psql"
    fake.write_text(f"#!/usr/bin/env bash\n{psql}\n")
    fake.chmod(0o755)
    out = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=60,
                         env={**os.environ, "HYPERCHAT_CHECK_PSQL": str(fake),
                              "HYPERCHAT_CHECK_PREFIX": str(tmp_path / "root")})
    return out.returncode, out.stdout


def answers(head="0102", state="protected", code=0) -> str:
    return f'if grep -q alembic_version; then echo "{head}"; else echo "{state}"; exit {code}; fi'


def test_the_query_asks_for_the_text_the_verifier_pins():
    """One source for the route and this check. Without 0102 in the tree the wanted text is not the current one, so the
    old function counts as missing; with it, a migration that changes the function must change the query too."""
    pins = [d["pins"]["ledger_creator_rate_set"] for d in verify.HEAD_DELTAS.values()
            if "ledger_creator_rate_set" in d.get("pins", {})]
    wanted = re.findall(r"'([0-9a-f]{32})'", PROTECTIONS)
    assert len(wanted) == 2 and wanted[1] == verify.HEAD_DELTAS["0067"]["pins"]["ledger_creator_rates_guard"]
    assert (wanted[0] == pins[-1]) == ("0102" in verify.HEAD_DELTAS) and wanted[0] != pins[0]


def test_the_release_steps_name_both_checks():
    readme = (REPO / "deploy/README.md").read_text(encoding="utf-8")
    for mode in ("pre", "post"):
        assert f"`bash deploy/tools/check-fee-protections.sh {mode} <dev|prod> <commit>`" in readme
    script = SCRIPT.read_text(encoding="utf-8")
    # the word it searches a release for: renamed in the code only, the check would see no fee route and pass
    assert "'set_creator_rate'" in script
    assert "set_creator_rate(" in (REPO / "backend/app/routers/ledger_fee_rates.py").read_text(encoding="utf-8")
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|ALTER|CREATE|DROP|GRANT|TRUNCATE)\b", script)  # read-only


@posix
@pytest.mark.parametrize("env", ["dev", "prod"])
def test_a_protected_release_passes_both_steps(tmp_path, env):
    release(tmp_path, env)
    assert check(tmp_path, "pre", env, ID)[0] == 0
    assert check(tmp_path, "post", env, ID, psql=answers())[0] == 0
    assert check(tmp_path, "post", env, ID, psql=answers(head="0114"))[0] == 0


@posix
def test_a_release_without_the_route_needs_nothing_but_must_be_a_release(tmp_path):
    release(tmp_path, route=False, query=None, migrations=())
    assert check(tmp_path, "pre", "prod", ID)[0] == check(tmp_path, "post", "prod", ID)[0] == 0
    for mode in ("pre", "post"):
        assert check(tmp_path, mode, "prod", "ffffffffffff")[0] == 1


@posix
@pytest.mark.parametrize("case, says", [
    ({"migrations": ()}, "not exactly one migration 0102"),
    ({"migrations": (GOOD_0102, GOOD_0102)}, "not exactly one migration 0102"),
    ({"migrations": ("SELECT 'step_up_required'::text",)}, "no effective_too_far rule"),  # 0102 before the limit
    ({"migrations": ("SELECT 'effective_too_far'::text",)}, "no step_up_required rule"),
    ({"query": None}, "not its protection query"), ({"query": ""}, "not its protection query"),
])
def test_pre_refuses_a_release_without_0102s_rules(tmp_path, case, says):
    release(tmp_path, **case)
    code, out = check(tmp_path, "pre", "prod", ID)
    assert code == 1 and out.startswith("FAIL") and says in out, out


@posix
@pytest.mark.parametrize("psql, says", [
    ("exit 2", "head could not be read"), ("exit 0", "head could not be read"),
    (answers(head="0101"), "before 0102"), (answers(head="x"), "head could not be read"),
    (answers(state="missing: fee setter"), "not protected (missing: fee setter)"),  # the version alone never passes
    (answers(state=""), "no answer"), (answers(state="protected?"), "not protected"),
    (answers(state="protected", code=3), "could not be read"),
])
def test_post_refuses_without_a_clear_yes_from_the_database(tmp_path, psql, says):
    release(tmp_path)
    code, out = check(tmp_path, "post", "prod", ID, psql=psql)
    assert code == 1 and out.startswith("FAIL") and says in out, out


@posix
def test_post_refuses_without_psql(tmp_path):
    release(tmp_path)
    out = subprocess.run(["bash", str(SCRIPT), "post", "prod", ID], capture_output=True, text=True,
                         env={**os.environ, "HYPERCHAT_CHECK_PSQL": str(tmp_path / "no-psql"),
                              "HYPERCHAT_CHECK_PREFIX": str(tmp_path / "root")})
    assert out.returncode == 1 and out.stdout.startswith("FAIL")


@posix
@pytest.mark.parametrize("args", [(), ("pre",), ("pre", "prod"), ("pre", "stage", ID), ("check", "prod", ID),
                                  ("post", "prod", "../etc"), ("post", "prod", "")])
def test_wrong_use_is_never_a_pass(tmp_path, args):
    assert check(tmp_path, *args)[0] == 2


# ── the real psql against the test database ─────────────────────────────────────

def real(role="hyperchat_readonly", port=None) -> str:
    name, default = target()  # a later option replaces the script's own
    return f'exec psql "$@" -h {PG_HOST} -p {port or default} -d {name} -U {role}'


@posix
@requires_db
def test_post_fails_before_0102_and_when_it_may_not_or_cannot_ask(tmp_path):
    release(tmp_path)
    with before_0102():  # once 0102 is in the tree the head still says so here: the version alone is no pass
        code, out = check(tmp_path, "post", "prod", ID, psql=real())
        assert code == 1 and ("before 0102" in out or "fee setter" in out), out
    assert check(tmp_path, "post", "prod", ID, psql=real(role="hyperchat_app"))[0] == 1  # no right to read the head
    assert check(tmp_path, "post", "prod", ID, psql=real(port=1))[0] == 1  # nothing listens there


@needs_0102
@posix
@requires_db
def test_post_passes_after_0102_and_fails_on_a_missing_or_changed_function(tmp_path):
    release(tmp_path)
    setter = "public.ledger_creator_rate_set(uuid, integer, timestamptz, text, uuid)"
    assert check(tmp_path, "post", "prod", ID, psql=real())[0] == 0
    for broken, repaired in (
            (f"ALTER FUNCTION {setter} RENAME TO another_setter",
             "ALTER FUNCTION public.another_setter(uuid, integer, timestamptz, text, uuid) RENAME TO "
             "ledger_creator_rate_set"),
            (f"ALTER FUNCTION {setter} SECURITY INVOKER", f"ALTER FUNCTION {setter} SECURITY DEFINER")):
        with fixture_db() as conn:
            conn.execute(broken)
            try:
                code, out = check(tmp_path, "post", "prod", ID, psql=real())
                assert code == 1 and "fee setter" in out, out
            finally:
                conn.execute(repaired)
    assert check(tmp_path, "post", "prod", ID, psql=real())[0] == 0
