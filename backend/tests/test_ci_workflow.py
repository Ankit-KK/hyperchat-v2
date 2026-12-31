"""The CI workflow (.github/workflows/ci.yml): triggers, concurrency, stable check names. Pins what the Actions-minutes
optimization must not lose. Since 2026-12-15 the database job runs in parts behind one unchanged check name.
Six gate checks since 2026-12-09: the PostgreSQL 15 compatibility job was retired (PostgreSQL 17 is the
only application version); PG15 stays only as installed tools for the historical backup-restore tests (see
tests/backup/test_pg15_historical_restore.py and the integration job)."""

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
CHECK_NAMES = {
    "unit": "Unit tests (no database)",
    "deploy-config": "Deployment configuration (nginx syntax + rate limits)",
    "integration": "PostgreSQL 17 part: ${{ matrix.part }}",
    "integration-result": "Database + integration tests (PostgreSQL 17)",  # the gate check, name unchanged
    "frontend": "Frontend (lint, typecheck, tests, build, guards)",
    "dependency-audit": "Dependency audit (pip-audit + pnpm audit)",
    "secret-scan": "Secret scan (gitleaks, full history)",
}


RESTORE = "tests/test_deploy_restore_services.py"


def test_pull_requests_and_main_run_and_branch_pushes_do_not():
    on = WORKFLOW[True]  # YAML 1.1 reads the key `on` as a boolean
    assert on["push"] == {"branches": ["main"]}
    assert on["pull_request"] is None  # default types: opened, synchronize, reopened
    assert "workflow_dispatch" in on
    assert "paths" not in str(on) and "paths-ignore" not in str(on)  # never skip a whole run by path


def test_only_superseded_runs_of_the_same_pull_request_are_cancelled():
    group, cancel = WORKFLOW["concurrency"]["group"], WORKFLOW["concurrency"]["cancel-in-progress"]
    assert "github.event.pull_request.number" in group  # one group per PR
    assert "github.sha" in group and "github.ref" not in group  # each main commit / manual run alone
    assert cancel == "${{ github.event_name == 'pull_request' }}"  # main is never cancelled


def test_check_names_are_stable_and_every_suite_still_runs():
    assert {job: spec["name"] for job, spec in WORKFLOW["jobs"].items()} == CHECK_NAMES
    integration = "\n".join(str(s.get("run", "")) for s in WORKFLOW["jobs"]["integration"]["steps"])
    assert "setup-test-db.sh" in integration and integration.count("python -m pytest -q") == 2  # full, unfiltered
    assert WORKFLOW["jobs"]["integration"]["services"]["postgres"]["image"].endswith("postgres:17")
    assert WORKFLOW["jobs"]["integration"]["env"]["HYPERCHAT_TEST_VERIFY_ADMIN"] == \
        "host=localhost port=5432 user=postgres dbname=postgres"  # 6a-2: the per-test verify template copies need the superuser
    assert len(WORKFLOW["jobs"]) == 7 and "postgres15" not in WORKFLOW["jobs"]  # six gate checks + the database parts
    assert "nginx_ratelimit_check.sh" in str(WORKFLOW["jobs"]["deploy-config"]["steps"])
    # DEV's own host (Ubuntu 24.04, nginx 1.24): the DEV files are checked on that nginx too
    dev_only = [s for s in WORKFLOW["jobs"]["deploy-config"]["steps"] if "HYPERCHAT_NGINX_DEV_ONLY=1" in str(s.get("run", ""))]
    assert len(dev_only) == 1 and "ubuntu:24.04" in dev_only[0]["run"]
    # Strix run 13: setup_cluster.sh on throwaway 15 + 17 clusters, PGDG through the pinned-key installer
    pg = str(WORKFLOW["jobs"]["deploy-config"]["steps"])
    assert "sudo env HYPERCHAT_THROWAWAY_HOST=1 bash tests/e2e/restore_start_service.sh" in pg
    assert "tests/e2e/postgres_cluster_check.sh" in pg and "HYPERCHAT_THROWAWAY_CONTAINER=1" in pg
    assert "pgdg-install.sh 15" in pg and "pgdg-install.sh 17" in pg
    audit = str(WORKFLOW["jobs"]["dependency-audit"]["steps"])  # security audit 2026-11-26
    assert "pip-audit --no-deps --disable-pip" in audit and "pnpm audit --audit-level high" in audit


def test_the_integration_result_needs_every_part_and_fails_when_database_tests_are_skipped():  # audit T-8
    job = WORKFLOW["jobs"]["integration"]
    parts = {p["part"]: p for p in job["strategy"]["matrix"]["include"]}
    runs = [s for s in job["steps"] if "python -m pytest" in str(s.get("run", ""))]
    assert len(runs) == 2 and all(s["run"].endswith(" --junitxml=junit.xml") for s in runs)
    upload = job["steps"][-1]  # the report is kept even when a pytest step failed; none at all is an error
    assert upload["uses"].startswith("actions/upload-artifact@") and upload["if"] == "${{ !cancelled() }}"
    assert upload["with"]["name"] == "junit-${{ matrix.part }}" and upload["with"]["if-no-files-found"] == "error"
    assert upload["with"]["path"] == "${{ matrix.dir }}/junit.xml"
    result = WORKFLOW["jobs"]["integration-result"]
    assert result["needs"] == "integration" and result["if"] == "${{ always() }}"  # skipped would count as passed
    assert 'test "${{ needs.integration.result }}" = success' in [s.get("run") for s in result["steps"]]
    assert not any("continue-on-error" in x for x in (job, result, *job["steps"], *result["steps"]))
    guard = result["steps"][-1]
    reports = [f"reports/junit-{part}/junit.xml" for part in parts]  # one per part: a new part must be read too
    assert guard["run"].split() == ["python3", "backend/tests/ci_guard.py", *reports]
    assert guard["if"] == "${{ !cancelled() }}"


def test_the_database_parts_cover_every_test_exactly_once():
    """The backend parts are one directory, one file, and everything but these two, so no test is dropped or run twice."""
    job = WORKFLOW["jobs"]["integration"]
    assert job["strategy"]["fail-fast"] is False
    assert job["strategy"]["matrix"] == {"include": [
        {"part": "database", "dir": "database"},
        {"part": "backend-payments", "dir": "backend", "tests": "tests/payments"},
        {"part": "backend-rest", "dir": "backend", "tests": f"--ignore=tests/payments --ignore={RESTORE}"},
        {"part": "backend-restore", "dir": "backend", "tests": RESTORE}]}
    assert (REPO / "backend/tests/payments").is_dir() and (REPO / "backend" / RESTORE).is_file()
    suites = {s["working-directory"]: s for s in job["steps"] if "python -m pytest" in str(s.get("run", ""))}
    assert {d: s["if"] for d, s in suites.items()} == {d: f"matrix.dir == '{d}'" for d in ("database", "backend")}
    assert suites["database"]["run"] == "python -m pytest -q -rs --junitxml=junit.xml"
    assert suites["backend"]["run"].count("${{ matrix.tests }}") == 1
    capture = next(s for s in job["steps"] if "ci-identity-capture.sh" in str(s.get("run", "")))
    assert capture["if"] == "matrix.dir == 'backend'"


UNIT = next(s for s in WORKFLOW["jobs"]["unit"]["steps"] if s.get("name") == "Backend")["run"]


def test_the_two_unit_runs_cover_every_test_exactly_once():
    runs = [line for line in UNIT.splitlines() if "python -m pytest" in line]
    assert len(runs) == 2 and f" {RESTORE} " in runs[0] and f"--ignore={RESTORE} " in runs[1]
    assert UNIT.count(RESTORE) == 2 and not re.search(r" -(k|m|x) |--(deselect|maxfail|co)", UNIT.replace("python -m", ""))


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize("rest, restore", [(0, 0), (1, 0), (0, 1), (1, 1)])
def test_either_unit_run_failing_fails_the_step_and_both_are_shown(tmp_path, rest, restore):
    fake = tmp_path / "python"
    fake.write_text(f'#!/bin/bash\ncase "$*" in *--ignore=*) echo the rest; exit {rest} ;; *) sleep 0.3; echo the restore script; exit {restore} ;; esac\n')
    fake.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path)}
    r = subprocess.run(["bash", "-e", "-c", UNIT], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == (rest or restore)
    assert "the rest" in r.stdout and "the restore script" in r.stdout


def test_the_database_job_captures_the_ci_identity_right_before_the_backend_suites():
    """OD-14: the verifier DB tests refuse unless the server matches a capture taken by the workflow itself, after
    the database is created and right before the FIRST backend pytest step."""
    steps = WORKFLOW["jobs"]["integration"]["steps"]
    runs = [str(s.get("run", "")) for s in steps]
    capture = runs.index("bash .github/scripts/ci-identity-capture.sh 17")
    setup = next(i for i, r in enumerate(runs) if "setup-test-db.sh" in r)
    backend = min(i for i, s in enumerate(steps) if s.get("working-directory") == "backend"
                  and runs[i].startswith("python -m pytest -q"))
    assert setup < capture == backend - 1
    diagnostic = "python -m pytest -q -ra --durations=25 --timeout=300" \
                 " --timeout-method=signal -o faulthandler_timeout=240"  # a hang fails with a traceback
    assert any(r.startswith(diagnostic) for r in runs)  # T-8 appends --junitxml for the skip guard


def test_the_frontend_job_runs_every_check_against_the_dev_api_and_is_scoped():
    job = WORKFLOW["jobs"]["frontend"]
    assert job["env"]["NEXT_PUBLIC_API_BASE_URL"] == "https://api.quicktestspace.site"
    steps = job["steps"]
    runs = [str(s.get("run", "")) for s in steps]
    for command in ("pnpm install --frozen-lockfile", "pnpm guard", "pnpm check:api", "pnpm format:check",
                    "pnpm lint", "pnpm typecheck", "pnpm test", "pnpm build"):
        assert command in runs, command
    assert steps[1]["id"] == "scope" and "frontend-scope.sh" in runs[1]
    gated = [s for s in steps if s.get("id") != "scope" and "actions/checkout" not in str(s.get("uses"))]
    assert all(s.get("if") == "steps.scope.outputs.run == 'true'" for s in gated)

# ── external fetches: every image pull and apt-get goes through the bounded retry (owner 2026-12-01) ────────────────
RETRY, APT = ".github/scripts/retry.sh", ".github/scripts/apt-install.sh"
_IMAGE = re.compile(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)+/[\w./-]+:[\w.-]+")  # a registry-qualified image reference


def _runs():
    for job, spec in WORKFLOW["jobs"].items():
        for step in spec.get("steps", []):
            if "run" in step:
                yield job, step.get("name", ""), step["run"]


def test_every_external_image_and_apt_fetch_in_ci_goes_through_the_retry_helper():
    """A transient registry quota or apt outage turned main red twice on 2026-12-01: every `docker pull` is
    `bash .github/scripts/retry.sh docker pull <image>`, every image a step runs is pulled that way first in the same
    step, and apt runs only through apt-install.sh (retried, then a mirror fallback). A new unretried fetch fails
    here. (Job `services` images are pulled by the runner itself, outside any step.)"""
    images_seen, apt_installs = 0, 0
    for job, name, run in _runs():
        pulled = set(re.findall(rf"bash (?:/repo/)?{re.escape(RETRY)} docker pull (\S+)", run))
        for line in run.splitlines():
            if re.search(r"\bdocker\s+pull\b", line):
                assert RETRY in line, (job, name, line)
            assert not re.search(r"\bapt(-get)?\s+(update|install)\b", line), (job, name, line)  # apt-install.sh only
            apt_installs += f"bash /repo/{APT} " in line
            if re.search(r"\bdocker\s+run\b", line):
                for image in _IMAGE.findall(line):
                    images_seen += 1
                    assert image in pulled, (job, name, image)
    assert images_seen >= 3 and apt_installs == 4  # nginx, ubuntu, postgres 15; all four apt installs (incl. the invoice-scan step and the DEV files on 24.04): not vacuous
    helper = (REPO / APT).read_text(encoding="utf-8")
    assert "azure.archive.ubuntu.com" in helper and "ftp.debian.org" in helper  # the official-mirror fallbacks
    assert "--error-on=any" in helper and "trusted=yes" not in helper and "allow-unauthenticated" not in helper


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize("distro, sources, fallback", [
    ("ubuntu", "URIs: http://archive.ubuntu.com/ubuntu/\n\nURIs: http://security.ubuntu.com/ubuntu/\n",
     "azure.archive.ubuntu.com"),
    ("debian", "URIs: http://deb.debian.org/debian\n\nURIs: http://deb.debian.org/debian-security\n", "ftp.debian.org"),
])
def test_apt_install_falls_back_to_an_official_mirror_and_fails_loudly_when_both_are_down(tmp_path, distro, sources,
                                                                                         fallback):
    """A fake apt-get fails while the sources name the default mirror and succeeds once they name the fallback; with
    the fallback down too the helper fails with apt's own code. The rewrite keeps signature checking (URIs only)."""
    etc, bin_ = tmp_path / "apt", tmp_path / "bin"
    (etc / "sources.list.d").mkdir(parents=True)
    (etc / "sources.list.d" / f"{distro}.sources").write_text(sources)
    (tmp_path / "os-release").write_text(f"ID={distro}\n")
    bin_.mkdir()
    (bin_ / "apt-get").write_text(f'#!/bin/bash\necho "$*" >> {tmp_path}/calls\n'
                                  f'grep -q "${{FALLBACK_UP:-{fallback}}}" {etc}/sources.list.d/* || exit 100\n')
    (bin_ / "apt-get").chmod(0o755)
    env = {"PATH": f"{bin_}:/usr/bin:/bin", "APT_ETC": str(etc), "OS_RELEASE": str(tmp_path / "os-release")}
    retry = (REPO / RETRY).read_text(encoding="utf-8").replace('${RETRY_DELAYS:-10 20 40 80}', '0 0')
    helper = tmp_path / "scripts"
    helper.mkdir()
    (helper / "retry.sh").write_text(retry)
    (helper / "apt-install.sh").write_text((REPO / APT).read_text(encoding="utf-8"))
    ok = subprocess.run(["bash", str(helper / "apt-install.sh"), "nginx"], env=env, capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr
    assert f"from the fallback mirror {fallback}" in ok.stderr
    rewritten = (etc / "sources.list.d" / f"{distro}.sources").read_text()
    assert not re.search(r"//(archive|security)\.ubuntu\.com|deb\.debian\.org", rewritten) and "trusted" not in rewritten
    calls = (tmp_path / "calls").read_text().splitlines()
    assert all("--error-on=any" in c for c in calls if " update" in f" {c}") and calls[-1].endswith("nginx")
    (etc / "sources.list.d" / f"{distro}.sources").write_text(sources)
    bad = subprocess.run(["bash", str(helper / "apt-install.sh"), "nginx"], env={**env, "FALLBACK_UP": "nowhere"},
                         capture_output=True, text=True)
    assert bad.returncode == 100 and "FAILED after" in bad.stderr


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs bash")
def test_the_retry_helper_retries_a_bounded_number_of_times_and_fails_loudly(tmp_path):
    script, counter = str(REPO / RETRY), tmp_path / "n"
    flaky = f'n=$(cat {counter} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {counter}; [ $n -ge 3 ]'
    env = {"PATH": "/usr/bin:/bin", "RETRY_DELAYS": "0 0 0 0"}
    ok = subprocess.run(["bash", script, "bash", "-c", flaky], env=env, capture_output=True, text=True)
    assert ok.returncode == 0 and counter.read_text().strip() == "3" and ok.stderr.count("retrying") == 2
    counter.unlink()
    bad = subprocess.run(["bash", script, "bash", "-c", flaky.replace("-ge 3", "-ge 99") + " || exit 7"], env=env,
                         capture_output=True, text=True)
    assert bad.returncode == 7 and counter.read_text().strip() == "5" and "FAILED after 5 attempts" in bad.stderr
    assert subprocess.run(["bash", script], env=env, capture_output=True).returncode == 2  # no command


def test_secret_scan_runs_a_pinned_gitleaks_over_the_full_history_and_fails_on_findings():
    """Audit T25: a pinned, checksum-verified gitleaks release over every commit reachable from HEAD; findings fail
    the job (exit code 1); a planted-token control runs first; allow-lists are narrow (a path AND a value shape)."""
    import tomllib

    job = WORKFLOW["jobs"]["secret-scan"]
    checkout = job["steps"][0]
    assert checkout["uses"] == "actions/checkout@v4" and checkout["with"]["fetch-depth"] == 0
    assert [s["run"] for s in job["steps"] if "run" in s] == ["bash .github/scripts/secret-scan.sh"]
    script = (REPO / ".github/scripts/secret-scan.sh").read_text(encoding="utf-8")
    version = re.search(r"^VERSION=(\d+\.\d+\.\d+)  # released (\d{4}-\d{2}-\d{2})$", script, re.M)
    assert version and re.search(r"^SHA256=[0-9a-f]{64}  # gitleaks_" + re.escape(version[1]) + r"_linux_x64\.tar\.gz$",
                                 script, re.M)
    assert "sha256sum -c" in script and f"bash \"$ROOT/{RETRY}\" curl" in script  # verified, fetched with retries
    assert "--exit-code 1" in script and "--redact" in script and "--log-opts=HEAD" in script
    assert "rev-parse --is-shallow-repository" in script and "FAIL control" in script
    config = tomllib.loads((REPO / ".gitleaks.toml").read_text(encoding="utf-8"))
    assert config["extend"] == {"useDefault": True} and "rules" not in config  # no default rule is replaced
    assert config["allowlists"]
    for allow in config["allowlists"]:
        assert allow["condition"] == "AND" and allow["paths"] and allow["regexes"], allow["description"]
        assert set(allow) <= {"description", "condition", "paths", "regexTarget", "regexes"}  # no stopwords/commits
        assert all(p.startswith("^") for p in allow["paths"] + allow["regexes"])
        assert all(r.endswith("$") for r in allow["regexes"])


def test_the_database_job_installs_matching_postgresql_tools_and_fails_on_a_tools_skip(job="integration", major="17"):
    """The backup / restore tests skipped in CI for want of PostgreSQL tools matching the server: the database job
    installs its pinned major from PGDG before the tests, points the tests at it, and its skip guard fails on such a
    skip (tests/ci_guard.py). It also installs the PG15 tools for the historical-set restore tests (their own test file
    checks the variables)."""
    spec = WORKFLOW["jobs"][job]
    assert spec["env"]["HYPERCHAT_TEST_PG_BIN"] == f"/usr/lib/postgresql/{major}/bin"
    runs = [s.get("run", "") for s in spec["steps"]]
    install = runs.index(f"sudo bash .github/scripts/pgdg-install.sh {major}")
    assert install < next(i for i, r in enumerate(runs) if "setup-test-db.sh" in r)
    guard = WORKFLOW["jobs"]["integration-result"]["steps"][-1]
    assert guard["run"].startswith("python3 backend/tests/ci_guard.py") and "!cancelled()" in guard["if"]
    assert sum("--junitxml=junit.xml" in r for r in runs) >= 1
    script = (REPO / ".github/scripts/pgdg-install.sh").read_text(encoding="utf-8")
    assert "FPR=B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8" in script and "Signed-By: $KEYRING" in script
    assert "trusted=yes" not in script and "create_main_cluster = false" in script
    assert f'bash "$HERE/retry.sh" curl' in script and 'bash "$HERE/apt-install.sh"' in script


def _clusters(tmp_path: Path, lsclusters: str | None) -> subprocess.CompletedProcess:
    """pgdg-install.sh's clusters() alone, under its own set -euo pipefail, with a PATH holding only the tools it
    uses (plus a fake pg_lsclusters when given) and an empty fake root for the two directories."""
    script = (REPO / ".github/scripts/pgdg-install.sh").read_text(encoding="utf-8")
    func = re.search(r"^clusters\(\) \{.*?^\}$", script, re.S | re.M).group(0)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("bash", "ls", "sort", "awk"):
        (bin_dir / tool).symlink_to(shutil.which(tool))
    if lsclusters is not None:
        (bin_dir / "pg_lsclusters").write_text(f"#!{shutil.which('bash')}\nprintf '%s\n' '{lsclusters}'\n")
        (bin_dir / "pg_lsclusters").chmod(0o755)
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    return subprocess.run([str(bin_dir / "bash"), "-c", f"set -euo pipefail\n{func}\nclusters"], capture_output=True,
                          text=True, env={"PATH": str(bin_dir), "PGDG_TEST_ROOT": str(root)})


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs bash (Linux)")
def test_pgdg_install_sees_no_cluster_on_a_host_without_postgresql_and_still_sees_one_that_exists(tmp_path):
    """Session 6: on a clean Debian/Ubuntu host neither pg_lsclusters nor /etc/postgresql exist yet; clusters()
    aborted the install (ls exit 2 under pipefail). Absent means an empty set; a real cluster is still listed, so the
    before/after comparison keeps catching an install that creates one."""
    (tmp_path / "a").mkdir()
    clean = _clusters(tmp_path / "a", None)
    assert clean.returncode == 0 and clean.stdout == "", clean.stderr
    (tmp_path / "b").mkdir()
    (tmp_path / "b/root/etc/postgresql/17/main").mkdir(parents=True)
    found = _clusters(tmp_path / "b", "17 main 5432 online postgres /var/lib/postgresql/17/main log")
    assert found.returncode == 0, found.stderr
    assert found.stdout.splitlines() == sorted(["cluster 17/main port 5432 online", f"{tmp_path}/b/root/etc/postgresql/17/main"])
