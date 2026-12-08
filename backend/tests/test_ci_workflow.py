"""The CI workflow (.github/workflows/ci.yml): triggers, concurrency, stable check names, and the PostgreSQL 15 job's
scope rule. Pins what the Actions-minutes optimization must not lose."""

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
SCOPE = REPO / ".github/scripts/pg15-scope.sh"
CHECK_NAMES = {
    "unit": "Unit tests (no database)",
    "deploy-config": "Deployment configuration (nginx syntax + rate limits)",
    "integration": "Database + integration tests (PostgreSQL 17)",
    "postgres15": "PostgreSQL 15 compatibility (migrations + permissions)",
    "frontend": "Frontend (lint, typecheck, tests, build, guards)",
    "dependency-audit": "Dependency audit (pip-audit + pnpm audit)",
    "secret-scan": "Secret scan (gitleaks, full history)",
}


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
    for job in ("integration", "postgres15"):  # 6a-2: the per-test verify template copies need the superuser
        assert WORKFLOW["jobs"][job]["env"]["HYPERCHAT_TEST_VERIFY_ADMIN"] == \
            "host=localhost port=5432 user=postgres dbname=postgres"
    assert "nginx_ratelimit_check.sh" in str(WORKFLOW["jobs"]["deploy-config"]["steps"])
    # DEV's own host (Ubuntu 24.04, nginx 1.24): the DEV files are checked on that nginx too
    dev_only = [s for s in WORKFLOW["jobs"]["deploy-config"]["steps"] if "HYPERCHAT_NGINX_DEV_ONLY=1" in str(s.get("run", ""))]
    assert len(dev_only) == 1 and "ubuntu:24.04" in dev_only[0]["run"]
    # Strix run 13: setup_cluster.sh on throwaway 15 + 17 clusters, PGDG through the pinned-key installer
    pg = str(WORKFLOW["jobs"]["deploy-config"]["steps"])
    assert "tests/e2e/postgres_cluster_check.sh" in pg and "HYPERCHAT_THROWAWAY_CONTAINER=1" in pg
    assert "pgdg-install.sh 15" in pg and "pgdg-install.sh 17" in pg
    audit = str(WORKFLOW["jobs"]["dependency-audit"]["steps"])  # security audit 2026-11-26
    assert "pip-audit --no-deps --disable-pip" in audit and "pnpm audit --audit-level high" in audit


def test_the_integration_job_fails_when_database_tests_are_skipped():  # audit T-8
    steps = WORKFLOW["jobs"]["integration"]["steps"]
    pytest_runs = [s for s in steps if "python -m pytest" in str(s.get("run", ""))]
    assert len(pytest_runs) == 2 and all(s["run"].endswith(" --junitxml=junit.xml") for s in pytest_runs)
    guard = steps[-1]  # last, after both reports exist; runs even when a pytest step failed
    assert guard["run"] == "python tests/ci_guard.py ../database/junit.xml junit.xml"
    assert guard["working-directory"] == "backend" and guard["if"] == "${{ !cancelled() }}"


def test_the_postgres15_job_excludes_only_the_postgres17_importer():
    steps = WORKFLOW["jobs"]["postgres15"]["steps"]
    runs = "\n".join(str(s.get("run", "")) for s in steps)
    assert "postgres:15" in runs and "'^15\\.'" in runs
    assert "--deselect tests/test_auth_hash_import.py" in runs and runs.count("--deselect") == 1
    args = [a for s in steps if s.get("working-directory") == "backend" for a in str(s.get("run", "")).split()]
    for suite in ("tests/auth", "tests/kyc", "tests/stepup", "tests/admin", "tests/onboarding", "tests/alerts",
                  "tests/backup",
                  "tests/payments/test_donation_history_guard_db.py",  # 0030: the per-role guard on DEV's PG 15
                  "tests/payments/test_donation_credit_db.py", "tests/dashboard/test_moderation_api.py",  # 0031
                  "tests/payments/test_accounting_db.py",  # 0032 reversal accounting
                  "tests/payments/test_figures_db.py",  # PAY-15 stage 4 live figures
                  "tests/payments/test_visibility_db.py",  # PAY-15 stage 5 visibility
                  "tests/payments/test_refund_snapshot_db.py",  # PAY-15 stage 5b refund snapshot
                  "tests/payments/test_activation_db.py",  # PAY-15 6a-1 (0034) accounting state and operations
                  "tests/payments/test_activation_concurrency_db.py",  # PAY-15 6a-1 lock order (C1-C13)
                  "tests/payments/test_k2_accounting_on_db.py",  # PAY-15 A6k-CI: K2 with accounting on
                  "tests/payments/test_operator_db.py",  # PAY-15 6a-3 operator CLI (OD-6a3-S)
                  "tests/payments/test_switch_db.py",  # PAY-15 6a-4 switch gate (F12-F14) and L4
                  "tests/payments/test_verify_db.py",  # PAY-15 6a-2 read-only verifier (OD-14: CI identity capture)
                  "tests/payments/test_integrity_db.py",  # T-9: every payments suite, the 0029 evidence too
                  "tests/payments/test_payments_db.py",
                  "tests/payments/test_dispute_leaves_figures_db.py",  # T-5
                  "tests/obs/test_suspended_creator_access_db.py",  # T-4
                  "tests/obs/test_player_failed_playback_db.py"):  # T-7
        assert any(suite == a or suite.startswith(a + "/") for a in args), suite  # listed, or its directory
    assert "tests/payments" in args  # T-9: the whole directory, not a hand-kept file list
    gated = [s for s in steps if s.get("id") != "scope" and "actions/checkout" not in str(s.get("uses"))]
    scoped = "steps.scope.outputs.run == 'true'"  # the skip guard also runs after a failed suite, still scope-gated
    assert all(s.get("if") == scoped or (str(s.get("run", "")).startswith("python tests/ci_guard.py")
                                         and s.get("if") == "${{ !cancelled() && " + scoped + " }}") for s in gated)


def test_both_database_jobs_capture_the_ci_identity_right_before_the_backend_suites():
    """OD-14: the verifier DB tests refuse unless the server matches a capture taken by the workflow itself, after
    the database is created and right before the FIRST backend pytest step (postgres15: the verifier DB step)."""
    for job, major in (("postgres15", "15"), ("integration", "17")):
        steps = WORKFLOW["jobs"][job]["steps"]
        runs = [str(s.get("run", "")) for s in steps]
        capture = runs.index(f"bash .github/scripts/ci-identity-capture.sh {major}")
        setup = next(i for i, r in enumerate(runs) if "setup-test-db.sh" in r)
        backend = min(i for i, s in enumerate(steps) if s.get("working-directory") == "backend"
                      and runs[i].startswith("python -m pytest -q"))
        assert setup < capture == backend - 1, job
    pg15 = [str(s.get("run", "")) for s in WORKFLOW["jobs"]["postgres15"]["steps"]]
    ignored = "--ignore=tests/payments/test_verify_db.py"  # the tests/payments directory run leaves it out
    verify = [r for r in pg15 if "tests/payments/test_verify_db.py" in r.replace(ignored, "")]
    assert all(ignored in r for r in pg15 if "tests/payments " in r + " ")
    diagnostic = "python -m pytest -q -ra --durations=25 --timeout=300" \
                 " --timeout-method=signal -o faulthandler_timeout=240"  # a hang fails with a traceback
    assert verify == [diagnostic + " tests/payments/test_verify_db.py"]  # once, its own step
    integration = [str(s.get("run", "")) for s in WORKFLOW["jobs"]["integration"]["steps"]]
    assert any(r.startswith(diagnostic) for r in integration)  # T-8 appends --junitxml for the skip guard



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

needs_git = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("git"), reason="needs bash and git")


@pytest.fixture
def repo(tmp_path):
    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True, text=True).stdout

    git("init", "-q")
    git("config", "user.email", "ci@example.invalid")
    git("config", "user.name", "ci")
    (tmp_path / "README.md").write_text("x")
    git("add", ".")
    git("commit", "-qm", "base")
    return tmp_path, git


def _scope(repo_dir: Path, base: str) -> str:
    out = repo_dir / "out"
    out.unlink(missing_ok=True)
    subprocess.run(["bash", str(SCOPE), base], cwd=repo_dir, check=True, capture_output=True,
                   env={"PATH": "/usr/bin:/bin", "GITHUB_OUTPUT": str(out)})
    return out.read_text().strip()


@needs_git
@pytest.mark.parametrize("path, expected", [
    ("docs/backup-recovery.md", "run=false"),
    ("deploy/nginx/site.conf", "run=false"),
    ("database/migrations/versions/0029_x.py", "run=true"),
    ("deploy/postgres/roles.sql", "run=true"),
    ("deploy/pay15-6b/sql/verify_0035.sql", "run=true"),  # the 6b packet SQL: proved in database/tests
    ("deploy/pay15-6b/w_window.sh", "run=true"),
    ("backend/app/kyc/service.py", "run=true"),
    ("backend/tests/stepup/test_x.py", "run=true"),
    ("backend/tests/payments/test_donation_history_guard_db.py", "run=true"),
    ("backend/tests/payments/test_donation_credit_db.py", "run=true"),
    ("backend/tests/payments/test_accounting_db.py", "run=true"),
    ("backend/tests/payments/test_figures_db.py", "run=true"),
    ("backend/tests/payments/test_visibility_db.py", "run=true"),
    ("backend/tests/payments/test_refund_snapshot_db.py", "run=true"),
    ("backend/app/payments/figures.py", "run=true"),
    ("backend/tests/payments/test_activation_db.py", "run=true"),
    ("backend/tests/payments/test_activation_concurrency_db.py", "run=true"),
    ("backend/app/payments/repository.py", "run=true"),  # 6a-1: the L-1 lock order lives here
    ("backend/app/payments/verify.py", "run=true"),  # 6a-2: catalog / role-sensitive SQL as hyperchat_readonly
    ("backend/tests/payments/test_verify_db.py", "run=true"),
    ("backend/tests/payments/test_operator_db.py", "run=true"),
    ("backend/app/payments/accounting_ops.py", "run=true"),  # 6a-3: owner writes through 0034/0035
    ("backend/tests/payments/test_operator_units.py", "run=false"),
    ("backend/tests/payments/test_switch_db.py", "run=true"),
    ("backend/app/payments/switch.py", "run=true"),  # 6a-4: catalog precondition and L4 as runtime roles
    ("backend/tests/payments/test_switch_units.py", "run=false"),
    ("backend/tests/payments/test_verify_units.py", "run=false"),
    ("backend/tests/payments/test_integrity_db.py", "run=true"),  # T-9: every payments DB suite runs on PG 15
    ("backend/tests/payments/test_dispute_leaves_figures_db.py", "run=true"),  # T-5
    ("backend/tests/obs/test_suspended_creator_access_db.py", "run=true"),  # T-4
    ("backend/tests/obs/test_player_failed_playback_db.py", "run=true"),  # T-7
    ("backend/tests/obs/test_obs_db.py", "run=false"),
    ("backend/tests/payments/test_accounting_units.py", "run=false"),
    ("backend/tests/dashboard/test_moderation_api.py", "run=true"),
    ("backend/tests/dashboard/test_x.py", "run=false"),
    ("backend/tests/payments/test_x.py", "run=false"),
    (".github/workflows/ci.yml", "run=true"),
    ("backend/requirements.txt", "run=true"),
])
def test_the_scope_rule(repo, path, expected):
    d, git = repo
    base = git("rev-parse", "HEAD").strip()
    (d / path).parent.mkdir(parents=True, exist_ok=True)
    (d / path).write_text("change")
    git("add", ".")
    git("commit", "-qm", "change")
    assert _scope(d, base) == expected


@needs_git
@pytest.mark.parametrize("base", ["", "0" * 40, "not-a-sha", "f" * 40])
def test_the_scope_rule_fails_open_without_a_usable_base(repo, base):
    d, _ = repo
    assert _scope(d, base) == "run=true"  # manual runs, a first push, an unknown base: run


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


@pytest.mark.parametrize("job,major", [("postgres15", "15"), ("integration", "17")])
def test_both_database_jobs_install_matching_postgresql_tools_and_fail_on_a_tools_skip(job, major):
    """The backup / restore tests skipped in CI for want of PostgreSQL tools matching the server: each database job
    installs its pinned major from PGDG before the tests, points the tests at it, and its skip guard fails on such a
    skip (tests/ci_guard.py)."""
    spec = WORKFLOW["jobs"][job]
    assert spec["env"]["HYPERCHAT_TEST_PG_BIN"] == f"/usr/lib/postgresql/{major}/bin"
    runs = [s.get("run", "") for s in spec["steps"]]
    install = runs.index(f"sudo bash .github/scripts/pgdg-install.sh {major}")
    assert install < next(i for i, r in enumerate(runs) if "setup-test-db.sh" in r)
    guard = spec["steps"][-1]
    assert guard["run"].startswith("python tests/ci_guard.py") and "!cancelled()" in guard["if"]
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
