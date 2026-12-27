"""Process and database-role isolation of the deployment files (S0; the step-up verifier from S1).

Static: every login role of roles.sql is reachable through the HyperChat pg_hba line (a missing role falls
through to the generic peer rule, which has no map, and cannot connect); each API OS user maps to exactly its
roles; every unit runs hardened as its own non-root user. Behaviour (bash, Linux): deploy/postgres/sync_pg_hba.sh
and the read-only server audit deploy/check_isolation.sh, against temporary files only.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_deploy_production import DEPLOY, REPO, read, unit

SVC_ROLES = {"hyperchat_app", "hyperchat_worker", "hyperchat_lifecycle", "hyperchat_auth"}
UNITS = {"systemd/hyperchat-api.service": "hyperchat", "systemd/hyperchat-worker.service": "hyperchat",
         "systemd/hyperchat-cleanup.service": "hyperchat", "systemd/hyperchat-prod-api.service": "hyperchat-prod",
         "systemd/hyperchat-prod-cleanup.service": "hyperchat-prod",
         "systemd/hyperchat-prod-worker.service": "hyperchat-prod",
         "systemd/hyperchat-stepup.service": "hyperchat-stepup",
         "systemd/hyperchat-prod-stepup.service": "hyperchat-prod-stepup",
         # 0054 processes (RG-1): /opt/<user>/ below is their own release tree, never the API's
         "systemd/hyperchat-alert-delivery.service": "hyperchat-alerts",
         "systemd/hyperchat-prod-alert-delivery.service": "hyperchat-prod-alerts",
         "systemd/hyperchat-paymonitor.service": "hyperchat-paymonitor",
         "systemd/hyperchat-prod-paymonitor.service": "hyperchat-prod-paymonitor",
         # 0088 (W8): the Stripe monitor, its own user and tree (not installed: a separate owner go)
         "systemd/hyperchat-paymonitor-stripe.service": "hyperchat-stripemon",
         "systemd/hyperchat-prod-paymonitor-stripe.service": "hyperchat-prod-stripemon",
         # 0065 (F-1): the exchange-rate writer, its own release tree too
         "systemd/hyperchat-rates.service": "hyperchat-rates",
         "systemd/hyperchat-prod-rates.service": "hyperchat-prod-rates",
         # the ledger poster (shadow), its own release tree too
         "systemd/hyperchat-ledger-poster.service": "hyperchat-ledger",
         "systemd/hyperchat-prod-ledger-poster.service": "hyperchat-prod-ledger",
         # 0099 (A5): the read-only settlement sync, its own user and tree
         "systemd/hyperchat-settlement-sync.service": "hyperchat-settle",
         "systemd/hyperchat-prod-settlement-sync.service": "hyperchat-prod-settle"}
# 0054 unit -> (OS user, module, env file name)
PROCESS_UNITS = {f"systemd/{svc}-{name}.service": (f"{svc}-{suffix}", module, env)
                 for svc in ("hyperchat", "hyperchat-prod")
                 for name, suffix, module, env in (("alert-delivery", "alerts", "alert_delivery", "alert-delivery.env"),
                                                   ("paymonitor", "paymonitor", "paymonitor", "paymonitor.env"),
                                                   ("paymonitor-stripe", "stripemon", "paymonitor --provider stripe",
                                                    "stripemon.env"),  # 0088 (W8)
                                                   ("rates", "rates", "public.exchange_rates", "rates.env"),
                                                   ("ledger-poster", "ledger", "ledger.poster", "ledger-poster.env"))}
# migration 0077 (D2): the invoice scanner unit -> its OS user. Not in UNITS / PROCESS_UNITS: it keeps no
# NoNewPrivileges (its one sudo call to the scan launcher needs setuid) and writes only the launcher's work directory.
INVSCAN_UNITS = {f"systemd/{svc}-invscan.service": f"{svc}-invscan"
                 for svc in ("hyperchat", "hyperchat-prod")}
# environment -> (API user, verifier user, ident map)
ENVS = {"dev": ("hyperchat", "hyperchat-stepup", "postgres/pg_ident.conf"),
        "prod": ("hyperchat-prod", "hyperchat-prod-stepup", "postgres/pg_ident.production.conf")}
needs_bash = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs bash (Linux)")


def login_roles() -> set[str]:
    return set(re.findall(r"\('(hyperchat_\w+)',\s*true\)", read("postgres/roles.sql")))


def hba_roles(text: str) -> set[str]:
    rules = [line.split() for line in text.splitlines() if line.strip() and not line.startswith("#")]
    mapped = [r for r in rules if r[-1] == "map=hyperchat"]
    assert len(mapped) == 1 and mapped[0][0] == "local" and mapped[0][-2:] == ["peer", "map=hyperchat"]
    assert all(r[-1] == "reject" for r in rules if r is not mapped[0])  # the rest: terminal rejects (Strix run 13)
    return set(mapped[0][2].split(","))


def ident(rel: str) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for line in read(rel).splitlines():
        if line.strip() and not line.startswith("#"):
            name, system, role = line.split()
            assert name == "hyperchat"
            out.setdefault(system, set()).add(role)
    return out


# ── static ──────────────────────────────────────────────────────────────────────

def test_every_login_role_has_a_pg_hba_rule_and_connect():
    roles = login_roles()
    assert roles == {"hyperchat_migrator", "hyperchat_app", "hyperchat_worker", "hyperchat_readonly",
                     "hyperchat_lifecycle", "hyperchat_auth", "hyperchat_stepup",
                     "hyperchat_payrecovery",  # 0053: the single-operator payment recovery
                     "hyperchat_paymonitor", "hyperchat_alertdelivery",  # 0054
                     "hyperchat_rates",  # 0065 (F-1)
                     "hyperchat_invoice_scan",  # migration 0077 (D2)
                     "hyperchat_ledger_poster",  # 0087: the ledger poster
                     "hyperchat_settle"}  # migration 0099 (A5)
    assert hba_roles(read("postgres/pg_hba.conf")) == roles
    for script in (DEPLOY / "postgres/setup_cluster.sh", REPO / ".github/scripts/setup-test-db.sh"):
        grant = re.search(r"GRANT CONNECT ON DATABASE .*? TO ([\w, ]+)", script.read_text()).group(1)
        assert {r.strip() for r in grant.split(",")} == roles, script
    audit = re.search(r'LOGIN_ROLES="([^"]+)"', read("check_isolation.sh")).group(1)
    assert set(audit.split()) == roles


@pytest.mark.parametrize("env", ENVS)
def test_each_os_user_maps_to_exactly_its_roles(env):
    user, verifier, rel = ENVS[env]
    other = ENVS["prod" if env == "dev" else "dev"]
    maps = ident(rel)
    assert maps[user] == SVC_ROLES and other[0] not in maps and other[1] not in maps
    assert maps[verifier] == {"hyperchat_stepup"}  # the verifier's user reaches its own role and nothing else
    assert [u for u, roles in maps.items() if "hyperchat_stepup" in roles] == [verifier]  # nobody else, not root
    # 0054: alert delivery and the payment monitor, each its own OS user reaching its own role only
    assert maps[f"{user}-alerts"] == {"hyperchat_alertdelivery"} and maps[f"{user}-paymonitor"] == {
        "hyperchat_paymonitor"} and maps[f"{user}-rates"] == {"hyperchat_rates"}  # 0065
    assert maps[f"{user}-invscan"] == {"hyperchat_invoice_scan"}  # migration 0077 (D2)
    assert maps[f"{user}-ledger"] == {"hyperchat_ledger_poster"}  # 0087
    assert maps[f"{user}-settle"] == {"hyperchat_settle"}  # migration 0099 (A5)
    assert maps[f"{user}-stripemon"] == {"hyperchat_paymonitor"}  # 0088 (W8): the Stripe monitor, OD-S08-1
    for role, owners in (("hyperchat_alertdelivery", [f"{user}-alerts"]),
                         ("hyperchat_paymonitor", [f"{user}-paymonitor", f"{user}-stripemon"]),
                         ("hyperchat_rates", [f"{user}-rates"]), ("hyperchat_invoice_scan", [f"{user}-invscan"]),
                         ("hyperchat_ledger_poster", [f"{user}-ledger"]), ("hyperchat_settle", [f"{user}-settle"])):
        assert [u for u, roles in maps.items() if role in roles] == owners  # nobody else, not root
    assert set(maps) == {"root", user, verifier, f"{user}-alerts", f"{user}-paymonitor", f"{user}-rates",
                         f"{user}-invscan", f"{user}-ledger", f"{user}-settle",
                         f"{user}-stripemon"}  # no other (the scanner's sandbox user {user}-pdfcheck: no row)
    assert "hyperchat_migrator" not in maps[user] and "hyperchat_readonly" not in maps[user]
    # 0053 (SEC-04, test 16): only root reaches the recovery role; the API and worker OS users never do
    assert [u for u, roles in maps.items() if "hyperchat_payrecovery" in roles] == ["root"]
    assert set().union(*maps.values()) <= hba_roles(read("postgres/pg_hba.conf"))
    audit = re.search(r'SVC_ROLES="([^"]+)"', read("check_isolation.sh")).group(1)
    assert set(audit.split()) == SVC_ROLES


@pytest.mark.parametrize("env", ENVS)
def test_the_verifier_has_no_network_and_a_socket_only_the_api_user_reaches(env):
    user, verifier, _ = ENVS[env]
    service, sock = unit(f"systemd/{verifier}.service"), read(f"systemd/{verifier}.socket")
    assert (service["User"], service["Group"]) == (verifier, verifier)
    assert (service["PrivateNetwork"], service["RestrictAddressFamilies"], service["IPAddressDeny"])         == ("yes", "AF_UNIX", "any")
    assert " ".join(service["ExecStart"].split()) == (f"/opt/{verifier}/current/venv/bin/uvicorn app.stepup.server:create_app "
                                    "--factory --fd 3 --workers 1 --no-access-log --no-server-header")
    assert service["EnvironmentFile"] == f"/etc/{verifier}/stepup.env" and "api.env" not in read(
        f"systemd/{verifier}.service")
    assert re.search(rf"^Requires={verifier}\.socket$", read(f"systemd/{verifier}.service"), re.M)
    socket = dict(line.split("=", 1) for line in sock.splitlines() if "=" in line and not line.startswith("#"))
    assert {k: socket[k] for k in ("ListenStream", "SocketUser", "SocketGroup", "SocketMode", "Accept")} == {
        "ListenStream": f"/run/{verifier}.sock", "SocketUser": verifier, "SocketGroup": user, "SocketMode": "0660",
        "Accept": "no"}


@pytest.mark.parametrize("rel", ["stepup.env.example", "stepup.env.production.example"])
def test_the_verifier_environment_templates_hold_only_verifier_settings(rel):
    from app.stepup.config import ALLOWED_KEYS, StepupSettings
    env = dict(line.split("=", 1) for line in read(rel).splitlines() if line and not line.startswith("#"))
    assert set(env) == ALLOWED_KEYS
    audit = re.search(r'STEPUP_KEYS="([^"]+)"', read("check_isolation.sh")).group(1)
    assert set(audit.split()) == ALLOWED_KEYS
    settings = StepupSettings(**{k[len("HYPERCHAT_"):].lower(): v for k, v in env.items()})
    production = rel == "stepup.env.production.example"
    assert (settings.webauthn_rp_id, settings.origins) == (
        ("hyperchat.space", ["https://hyperchat.space"]) if production
        else ("quicktestspace.site", ["https://app.quicktestspace.site"]))
    api = dict(line.split("=", 1) for line in read("api.env.production.example" if production else "api.env.example")
               .splitlines() if line and not line.startswith("#"))
    assert api["HYPERCHAT_FRONTEND_URL"] in settings.origins  # passkeys are used on the frontend the API trusts
    assert (env["HYPERCHAT_DB_NAME"], env["HYPERCHAT_DB_PORT"]) == (api["HYPERCHAT_DB_NAME"], api["HYPERCHAT_DB_PORT"])


def test_the_isolation_audit_covers_the_api_worker_and_cleanup_of_each_environment():
    script = (DEPLOY / "check_isolation.sh").read_text()
    units = dict(re.findall(r'UNITS="([^"]+)";\s+PGCONF=/etc/postgresql/(\S+)', script)[i][::-1] for i in range(2))
    assert set(units["15/restoretest"].split()) == {"hyperchat-api", "hyperchat-worker", "hyperchat-cleanup"}
    assert set(units["17/hyperchat"].split()) == {"hyperchat-prod-api", "hyperchat-prod-worker", "hyperchat-prod-cleanup"}
    for name in units["17/hyperchat"].split():
        assert (DEPLOY / f"systemd/{name}.service").is_file(), name


@pytest.mark.parametrize("rel,user", UNITS.items())
def test_every_unit_runs_hardened_as_its_own_user(rel, user):
    u = unit(rel)
    assert (u["User"], u["Group"]) == (user, user) and user != "root"
    for key, value in {"NoNewPrivileges": "yes", "ProtectSystem": "strict", "ProtectHome": "yes",
                       "PrivateTmp": "yes", "CapabilityBoundingSet": "", "AmbientCapabilities": "",
                       "UMask": "0077"}.items():
        assert u.get(key) == value, (rel, key)
    root = f"/opt/{user}/"
    assert u["ExecStart"].startswith(root) and u["WorkingDirectory"].startswith(root)


@pytest.mark.parametrize("rel,expected", INVSCAN_UNITS.items())
def test_the_invoice_scanner_runs_from_its_own_tree_as_its_own_user(rel, expected):
    """Migration 0077 (D2): its own user, group, tree and env file like the 0054 processes (it shares no file with
    the sandbox user: the launcher takes each document on stdin); no supplementary group, no API or step-up path."""
    from tests.test_deploy_production import _directives
    user = expected
    u = unit(rel)
    assert (u["User"], u["Group"]) == (user, user) and user != "root"
    assert u["WorkingDirectory"] == f"/opt/{user}/current/backend"
    assert u["ExecStart"] == f"/opt/{user}/current/venv/bin/python -m app.agency.invoice_scan"
    assert u["EnvironmentFile"] == f"/etc/{user}/invscan.env"
    text = _directives(rel)
    assert "SupplementaryGroups" not in text and "DynamicUser" not in text
    for other in ("/opt/hyperchat/", "/opt/hyperchat-prod/", "/etc/hyperchat/", "/etc/hyperchat-prod/", "stepup"):
        assert other not in text, (rel, other)
    assert (u["ProtectSystem"], u["ProtectHome"], u["PrivateTmp"]) == ("strict", "yes", "yes")
    assert u["ReadWritePaths"] == "/var/lib/hyperchat-invoice-scan-work" and "StateDirectory" not in text


@pytest.mark.parametrize("rel,expected", PROCESS_UNITS.items())
def test_each_0054_process_runs_from_its_own_tree_without_the_api_group(rel, expected):
    """RG-1: the API's tree is root:<API user> 0750, so these users run a copy in /opt/<user> (release-trees.sh). The
    API's group would also open api.env and the step-up socket to them: never a supplementary group."""
    from tests.test_deploy_production import _directives
    user, module, env = expected
    u = unit(rel)
    assert u["WorkingDirectory"] == f"/opt/{user}/current/backend"
    # the venv's python itself: a copied console script's shebang would still name the API's tree
    assert u["ExecStart"] == f"/opt/{user}/current/venv/bin/python -m app.{module}"
    assert u["EnvironmentFile"] == f"/etc/{user}/{env}"
    text = _directives(rel)
    assert "SupplementaryGroups" not in text and "DynamicUser" not in text
    for other in ("/opt/hyperchat/", "/opt/hyperchat-prod/", "/etc/hyperchat/", "/etc/hyperchat-prod/", "stepup"):
        assert other not in text, (rel, other)
    for key in ("PrivateDevices", "ProtectKernelTunables", "ProtectKernelModules", "ProtectKernelLogs",
                "ProtectControlGroups", "ProtectClock", "ProtectHostname", "RestrictNamespaces", "RestrictRealtime",
                "RestrictSUIDSGID", "LockPersonality"):
        assert u[key] == "yes", (rel, key)  # every hardening line kept
    assert (u["SystemCallArchitectures"], u["MemoryMax"]) == ("native", "256M")


@pytest.mark.parametrize("svc", ["hyperchat", "hyperchat-prod"])
def test_the_ledger_poster_has_no_network_and_a_bounded_timer(svc):
    u = unit(f"systemd/{svc}-ledger-poster.service")
    assert (u["Type"], u["PrivateNetwork"], u["RestrictAddressFamilies"]) == ("oneshot", "yes", "AF_UNIX")
    timer = read(f"systemd/{svc}-ledger-poster.timer")
    assert "OnUnitInactiveSec=15min" in timer and "WantedBy=timers.target" in timer
    env = read("ledger-poster.env.example")
    assert "HYPERCHAT_DB_USER=hyperchat_ledger_poster" in env and "HYPERCHAT_LEDGER_POSTER_ENABLED=false" in env


def test_the_release_tool_and_the_audit_name_the_same_trees_as_the_units():
    tool, audit = read("tools/release-trees.sh"), read("check_isolation.sh")
    assert 'TREES="hyperchat-alerts hyperchat-paymonitor hyperchat-rates hyperchat-invscan"' in tool
    assert 'TREES="hyperchat-prod-alerts hyperchat-prod-paymonitor hyperchat-prod-rates hyperchat-prod-invscan"' in tool
    assert 'PU="$SVC-$SUFFIX"; PAPP="/opt/$PU"' in audit
    # the Stripe monitor's (0088, W8), the ledger poster's and the settlement sync's (0099) trees are optional until they
    # exist, then held to every rule
    assert ('dev) OPTIONAL="hyperchat-stripemon hyperchat-ledger hyperchat-settle" ;; '
            'prod) OPTIONAL="hyperchat-prod-stripemon hyperchat-prod-ledger hyperchat-prod-settle"') in tool
    # a new process with a tree of its own must be in one of the lists; only the verifier is switched by itself
    named = {t for part in re.findall(r'(?:TREES|OPTIONAL)="(hyperchat[^"$]*)"', tool) for t in part.split()}
    run = {m[1] for unit in (DEPLOY / "systemd").glob("*.service")
           for m in re.finditer(r"^ExecStart=/opt/([\w-]+)/current/venv/", unit.read_text(encoding="utf-8"), re.M)}
    apart = {"hyperchat", "hyperchat-prod", "hyperchat-stepup", "hyperchat-prod-stepup"}  # the API's own two, the verifier's
    assert apart < run and run - apart == named
    assert '"stripemon paymonitor-stripe stripemon.env paymonitor paymonitor.env paymonitor --provider stripe"' in audit


def test_the_stripe_monitor_env_example_holds_no_payment_provider_value():
    """0088 (W8): its own env file, so it never holds the Razorpay monitor's keys; its Stripe key is a credential."""
    text = read("stripemon.env.example")
    names = re.findall(r"^#?\s*(HYPERCHAT_\w+)=", text, re.M)
    assert names and not any(w in n for n in names for w in ("RAZORPAY", "STRIPE", "SECRET", "KEY", "TOKEN"))
    assert "HYPERCHAT_DB_USER=hyperchat_paymonitor" in text
    assert "release-trees.sh" in read("tools/check-alert-delivery.sh")


@pytest.mark.parametrize("rel", ["systemd/hyperchat-api.service", "systemd/hyperchat-cleanup.service",
                                 "systemd/hyperchat-prod-api.service", "systemd/hyperchat-prod-cleanup.service"])
def test_the_api_and_cleanup_may_append_to_the_kyc_restore_witness(rel):
    # Security audit run-4: ProtectSystem=strict mounts /var/lib read-only for these units; the KYC witness
    # (docs/kyc-rollout.md, HYPERCHAT_KYC_WITNESS_PATH) lives in /var/lib/hyperchat-kyc and must stay writable.
    assert unit(rel).get("ReadWritePaths", "").split() == ["-/var/lib/hyperchat-kyc"], rel
    assert "/var/lib/hyperchat-kyc/" in read("api.env.example")  # the documented witness path is inside it


# ── sync_pg_hba.sh ──────────────────────────────────────────────────────────────

GENERIC = ("# default\n"
           "local   all             postgres                                peer\n"
           "# TYPE  DATABASE        USER            ADDRESS                 METHOD\n"
           "local   all             all                                     peer\n"
           "host    all             all             127.0.0.1/32            scram-sha-256\n"
           "local   replication     all                                     peer\n")
GENERIC_RULE = "local   all             all                                     peer"
WANT = [line for line in read("postgres/pg_hba.conf").splitlines() if line and not line.startswith("#")][0]
TERMINAL = [line for line in read("postgres/pg_hba.conf").splitlines()
            if line and not line.startswith("#") and "map=hyperchat" not in line]
STALE = "local all hyperchat_migrator,hyperchat_app peer map=hyperchat"


def sync(tmp_path: Path, current: str) -> subprocess.CompletedProcess:
    (tmp_path / "pg_hba.conf").write_text(current)
    return subprocess.run(["bash", str(DEPLOY / "postgres/sync_pg_hba.sh"), str(DEPLOY / "postgres/pg_hba.conf"),
                           str(tmp_path / "pg_hba.conf")], capture_output=True, text=True)


def without_hyperchat(text: str) -> list[str]:
    return [line for line in text.splitlines() if "map=hyperchat" not in line and line not in TERMINAL]


def placed_first(text: str) -> bool:
    """The HyperChat rule is the first local rule whose user column could match a HyperChat role."""
    for line in text.splitlines():
        fields = line.split("#")[0].split()
        if fields[:1] == ["local"] and (fields[2] == "all" or fields[2][0] in "+@" or "hyperchat_" in fields[2]):
            return line == WANT
    return False


@needs_bash
def test_sync_inserts_above_the_generic_rule_and_is_idempotent(tmp_path):
    first = sync(tmp_path, GENERIC)
    assert first.returncode == 0, first.stderr
    assert placed_first(first.stdout) and without_hyperchat(first.stdout) == GENERIC.splitlines()
    assert first.stdout.splitlines()[-len(TERMINAL):] == TERMINAL  # the terminal rejects end the file
    assert sync(tmp_path, first.stdout).stdout == first.stdout


def test_the_template_ends_with_a_local_and_a_host_reject_rule():
    assert [line.split() for line in TERMINAL] == [["local", "all", "all", "reject"],
                                                   ["host", "all", "all", "all", "reject"]]


@needs_bash
def test_sync_refuses_to_move_the_terminal_rules_below_a_rule_appended_after_them(tmp_path):
    """Moving a reject down can only open the rules it passes, so a rule found after the terminal rules is refused
    (the operator decides), never silently enabled."""
    first = sync(tmp_path, GENERIC).stdout
    assert all(first.splitlines().count(rule) == 1 for rule in TERMINAL)
    out = sync(tmp_path, first + "local   all   bob   trust\n")
    assert out.returncode == 1 and out.stdout == "" and "not moving it" in out.stderr


@needs_bash
@pytest.mark.parametrize("text,why", [
    (GENERIC.replace("postgres                                peer", "postgres reject"), "does not admit it"),
    ("local all +dba peer\n" + GENERIC, "does not admit it"),  # a group: this script cannot tell
    ("host all all 127.0.0.1/32 md5\nlocal all hyperchat_app peer map=hyperchat\n", "admits user postgres"),
    ("local all all reject\n" + GENERIC, "not moving it"),  # an operator's own reject above other rules
])
def test_sync_never_writes_a_file_that_could_lock_out_postgres_or_open_a_rule(tmp_path, text, why):
    out = sync(tmp_path, text)
    assert out.returncode == 1 and out.stdout == "" and why in out.stderr


@needs_bash
def test_sync_refuses_a_template_rule_that_is_neither_the_hyperchat_rule_nor_a_reject(tmp_path):
    template = tmp_path / "template"
    template.write_text(read("postgres/pg_hba.conf") + "local all all trust\n")
    (tmp_path / "pg_hba.conf").write_text(GENERIC)
    out = subprocess.run(["bash", str(DEPLOY / "postgres/sync_pg_hba.sh"), str(template), str(tmp_path / "pg_hba.conf")],
                         capture_output=True, text=True)
    assert out.returncode == 1 and out.stdout == "" and "terminal reject" in out.stderr


# ── sync_pg_ident.sh ────────────────────────────────────────────────────────────

def sync_ident(tmp_path: Path, template: str, current: str) -> subprocess.CompletedProcess:
    (tmp_path / "pg_ident.conf").write_text(current)
    return subprocess.run(["bash", str(DEPLOY / "postgres/sync_pg_ident.sh"), str(DEPLOY / template),
                           str(tmp_path / "pg_ident.conf")], capture_output=True, text=True)


def map_lines(text: str) -> list[tuple[str, ...]]:
    return [tuple(line.split()) for line in text.splitlines() if line.split()[:1] == ["hyperchat"]]


def template_lines(rel: str) -> list[tuple[str, ...]]:
    return [tuple(line.split()) for line in read(rel).splitlines() if line.strip() and not line.startswith("#")]


@needs_bash
def test_ident_sync_adds_missing_lines_removes_stale_ones_and_never_duplicates(tmp_path):
    """The old setup_cluster.sh appended the DEV map once: a production cluster kept the DEV user's lines and
    an older cluster missed later mappings. The map becomes exactly the cluster's template."""
    dev = template_lines("postgres/pg_ident.conf")
    old = "# MAPNAME SYSTEM PG\nother  bob  bob\n" + "".join(" ".join(t) + "\n" for t in dev[:5]) + \
          "hyperchat   root   hyperchat_app\nother  alice  alice\n"  # the old DEV append (older), a duplicate
    out = sync_ident(tmp_path, "postgres/pg_ident.production.conf", old)
    assert out.returncode == 0, out.stderr
    assert map_lines(out.stdout) == template_lines("postgres/pg_ident.production.conf")
    assert not any(t[1] == "hyperchat" for t in map_lines(out.stdout))  # the DEV user is gone from production
    assert [line for line in out.stdout.splitlines() if not line.startswith("hyperchat")] == [
        "# MAPNAME SYSTEM PG", "other  bob  bob", "other  alice  alice"]  # other maps and comments kept, in place
    assert sync_ident(tmp_path, "postgres/pg_ident.production.conf", out.stdout).stdout == out.stdout  # idempotent
    added = sync_ident(tmp_path, "postgres/pg_ident.conf", old)
    assert map_lines(added.stdout) == dev  # an older DEV cluster gets the later mappings (stepup, alerts, monitor)


@needs_bash
def test_ident_sync_appends_to_a_file_without_the_map_and_refuses_includes(tmp_path):
    out = sync_ident(tmp_path, "postgres/pg_ident.conf", "# empty\n")
    assert out.returncode == 0 and map_lines(out.stdout) == template_lines("postgres/pg_ident.conf")
    bad = sync_ident(tmp_path, "postgres/pg_ident.conf", "include_dir conf.d\n")
    assert bad.returncode == 1 and bad.stdout == "" and "include" in bad.stderr


def test_setup_cluster_syncs_each_clusters_own_map_and_no_longer_appends_once():
    script = read("postgres/setup_cluster.sh")
    assert re.search(r'17/hyperchat\)\s+IDENT="\$HERE/pg_ident\.production\.conf"', script)
    assert re.search(r'15/restoretest\)\s+IDENT="\$HERE/pg_ident\.conf"', script)
    # DEV on its own PostgreSQL 17 host: the DEV map, never the production one
    assert re.search(r'17/hyperchat_dev\)\s+IDENT="\$HERE/pg_ident\.conf"', script)
    assert not re.search(r'17/hyperchat_dev\)\s+IDENT="\$HERE/pg_ident\.production\.conf"', script)
    assert re.search(r"\*\) echo .*no ident map.*exit 1", script)  # any other cluster is refused
    assert ">> \"$CONF/pg_ident.conf\"" not in script and "sync_pg_ident.sh" in script
    for check in ("pg_hba_file_rules", "pg_ident_file_mappings", "restore_backups"):
        assert check in script


def test_roles_sql_reasserts_every_declared_role_as_designed():
    """Strix run 13: the re-assert block names every role of the CREATE list with the same LOGIN, and NOINHERIT
    exactly where the ALTER lines set it (a role added to the list, e.g. by a migration, must be added there too)."""
    sql = read("postgres/roles.sql")
    declared = dict(re.findall(r"\('(hyperchat_\w+)',\s*(true|false)\)", sql))
    spec = {n: (login, inherit) for n, login, inherit in
            re.findall(r"\('(hyperchat_\w+)',\s*'(LOGIN|NOLOGIN)',\s*'(INHERIT|NOINHERIT)'\)", sql)}
    assert set(spec) == set(declared) and len(declared) == 17  # 17 since 0114 (Q-87), 13 since 0067 (ledger), 14 since 0077, 15 since 0087, 16 since 0099
    assert all((spec[n][0] == "LOGIN") == (declared[n] == "true") for n in declared)
    noinherit = set(re.findall(r"ALTER ROLE (hyperchat_\w+) NOINHERIT", sql))
    assert {n for n, (_, inherit) in spec.items() if inherit == "NOINHERIT"} == noinherit
    for attr in ("NOSUPERUSER", "NOCREATEDB", "NOCREATEROLE", "NOREPLICATION", "NOBYPASSRLS", "REVOKE", "GRANTED BY",
                 "RAISE EXCEPTION"):
        assert attr in sql.split("-- Re-assert")[1]


def test_roles_sql_designs_exactly_the_memberships_the_verifier_permits():
    """Owner decision Q-87: the server audit (check_isolation.sh runs roles.sql through roles_audit.sh) and the payment
    verifier know the same memberships, with the same options; the reader can be reached by no login rule."""
    from app.payments import verify
    sql = re.sub(r"--.*", "", read("postgres/roles.sql"))
    designed = {tuple(reversed(e.split(">"))) for e in re.findall(r"'(hyperchat_\w+>hyperchat_\w+)'", sql)}
    assert designed == {(verify.MIGRATOR, verify.OWNER)} | verify.head_expectations(verify.EXPECTED_HEADS[-1]).memberships
    assert re.findall(r"WITH (ADMIN [^']+)'", sql) == ["ADMIN FALSE, INHERIT FALSE, SET TRUE"]
    for path in ("postgres/pg_hba.conf", "postgres/pg_ident.conf", "postgres/pg_ident.production.conf"):
        assert "hyperchat_history" not in read(path)


@needs_bash
def test_sync_replaces_a_stale_rule_that_already_takes_effect_in_place(tmp_path):
    stale = GENERIC.replace("# TYPE", STALE + "\n# TYPE")  # above the generic rule, a comment in between
    out = sync(tmp_path, stale)
    assert out.returncode == 0 and placed_first(out.stdout) and STALE not in out.stdout
    assert out.stdout.splitlines() == stale.replace(STALE, WANT).splitlines() + TERMINAL  # same position


@needs_bash
@pytest.mark.parametrize("earlier", [None, "local all hyperchat_auth md5", "local all +staff peer",
                                     "local all @admins peer"])
def test_sync_moves_a_shadowed_rule_above_the_first_rule_that_could_match(tmp_path, earlier):
    shadowed = GENERIC if earlier is None else GENERIC.replace(GENERIC_RULE, earlier + "\n" + GENERIC_RULE)
    shadowed += STALE + "\n# trailing comment\n"  # below every rule that could match: PostgreSQL never uses it
    out = sync(tmp_path, shadowed)
    assert out.returncode == 0, out.stderr
    assert placed_first(out.stdout) and out.stdout.count("map=hyperchat") == 1
    assert out.stdout.splitlines().index(WANT) + 1 == out.stdout.splitlines().index(earlier or GENERIC_RULE)
    assert without_hyperchat(out.stdout) == without_hyperchat(shadowed)  # unrelated rules and comments preserved
    assert sync(tmp_path, out.stdout).stdout == out.stdout  # idempotent once moved


@needs_bash
@pytest.mark.parametrize("text", [
    "host all all 127.0.0.1/32 scram-sha-256\n",  # nowhere to place the rule
    GENERIC + STALE + "\n" + WANT + "\n",  # ambiguous: two HyperChat rules
    "include_dir conf.d\n" + GENERIC,  # rules this script cannot order
    GENERIC.replace(GENERIC_RULE, "local   all   \\\n   all   peer"),  # a continuation line
])
def test_sync_fails_closed_on_files_it_cannot_order(tmp_path, text):
    out = sync(tmp_path, text)
    assert out.returncode == 1 and out.stdout == "" and "pg_hba.conf" in out.stderr


# ── check_isolation.sh ──────────────────────────────────────────────────────────

RELEASE = "opt/hyperchat/releases/abc123"


def link(path: Path, target: Path) -> None:
    """A relative symlink (an absolute one would leave the fake root)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(os.path.relpath(target, path.parent))


def fake_dev(root: Path) -> None:
    """A correct DEV layout under `root`, owned by the test user (the audit's owner/group are overridden): a release
    with a venv whose python links outside the release, as `python -m venv` makes it, and `current`."""
    release = root / RELEASE
    (release / "backend/app").mkdir(parents=True)
    (release / "backend/app/main.py").write_text("")
    (root / "usr/bin").mkdir(parents=True)
    (root / "usr/bin/python3.14").write_text("")
    link(release / "venv/bin/python3.14", root / "usr/bin/python3.14")
    link(release / "venv/bin/python", release / "venv/bin/python3.14")
    (release / "venv/lib/python3.14/site-packages").mkdir(parents=True)
    (release / "venv/lib/python3.14/site-packages/dep.py").write_text("")
    link(release / "venv/lib64", release / "venv/lib")  # a directory link inside the release, as venv makes it
    link(root / "opt/hyperchat/current", release)
    (root / "etc/hyperchat").mkdir(parents=True)
    (root / "etc/hyperchat/api.env").write_text("HYPERCHAT_APP_ENV=development\n")
    (root / "etc/systemd/system").mkdir(parents=True)
    for name in ("hyperchat-api", "hyperchat-worker"):
        shutil.copy(DEPLOY / f"systemd/{name}.service", root / f"etc/systemd/system/{name}.service")
    shutil.copy(DEPLOY / "systemd/hyperchat-api.socket", root / "etc/systemd/system/hyperchat-api.socket")  # NV5-2
    pg = root / "etc/postgresql/15/restoretest"
    pg.mkdir(parents=True)
    (pg / "pg_hba.conf").write_text(GENERIC.replace("# TYPE", WANT + "\n# TYPE") + "\n".join(TERMINAL) + "\n")
    (pg / "pg_ident.conf").write_text(read("postgres/pg_ident.conf"))
    (root / "mountinfo").write_text("22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n")
    for path in [root, *root.rglob("*")]:
        if not path.is_symlink():
            path.chmod(0o750 if path.is_dir() else 0o640)


def fake_prod(root: Path) -> None:
    """The same layout as production's: its own release tree, env file, units, cluster and ident map."""
    fake_dev(root)
    for old, new in ((root / "opt/hyperchat", root / "opt/hyperchat-prod"),
                     (root / "etc/hyperchat", root / "etc/hyperchat-prod"),
                     (root / "etc/postgresql/15/restoretest", root / "etc/postgresql/17/hyperchat")):
        new.parent.mkdir(parents=True, exist_ok=True)
        old.rename(new)  # the links are relative and stay inside the moved tree
    system = root / "etc/systemd/system"
    for old in list(system.iterdir()):
        old.unlink()
    for name in ("hyperchat-prod-api.service", "hyperchat-prod-worker.service", "hyperchat-prod-api.socket"):
        shutil.copy(DEPLOY / f"systemd/{name}", system / name)
        (system / name).chmod(0o640)
    (root / "etc/postgresql/17/hyperchat/pg_ident.conf").write_text(read("postgres/pg_ident.production.conf"))
    for path in (root / "etc/postgresql/17", root / "etc/postgresql"):
        path.chmod(0o750)


def audit(root: Path, pgroup: str | None = None, env_name: str = "dev") -> subprocess.CompletedProcess:
    import grp
    import pwd
    group = grp.getgrgid(os.getgid()).gr_name
    env = {**os.environ, "HYPERCHAT_CHECK_PREFIX": str(root),
           "HYPERCHAT_CHECK_OWNER": pwd.getpwuid(os.getuid()).pw_name, "HYPERCHAT_CHECK_ROOTGROUP": group,
           "HYPERCHAT_CHECK_GROUP": group, "HYPERCHAT_CHECK_VGROUP": group, "HYPERCHAT_CHECK_PGROUP": pgroup or group,
           "HYPERCHAT_CHECK_MOUNTINFO": str(root / "mountinfo")}
    return subprocess.run(["bash", str(DEPLOY / "check_isolation.sh"), env_name], capture_output=True, text=True, env=env,
                          timeout=60)  # a cycle must end the audit, never hang it


def fake_verifier(root: Path) -> None:
    """The step-up verifier installed next to the DEV API, correctly (S1)."""
    release = root / "opt/hyperchat-stepup/releases/abc123"
    (release / "backend/app/stepup").mkdir(parents=True)
    (release / "backend/app/stepup/server.py").write_text("")
    link(root / "opt/hyperchat-stepup/current", release)
    (root / "etc/hyperchat-stepup").mkdir(parents=True)
    shutil.copy(DEPLOY / "stepup.env.example", root / "etc/hyperchat-stepup/stepup.env")
    for name in ("hyperchat-stepup.service", "hyperchat-stepup.socket"):
        shutil.copy(DEPLOY / f"systemd/{name}", root / f"etc/systemd/system/{name}")
    pg = root / "etc/postgresql/15/restoretest"
    for path in [root / "opt/hyperchat-stepup", *(root / "opt/hyperchat-stepup").rglob("*"),
                 root / "etc/hyperchat-stepup", root / "etc/hyperchat-stepup/stepup.env",
                 root / "etc/systemd/system/hyperchat-stepup.service", root / "etc/systemd/system/hyperchat-stepup.socket",
                 pg / "pg_ident.conf"]:
        if not path.is_symlink():
            path.chmod(0o750 if path.is_dir() else 0o640)


@needs_bash
def test_the_audit_passes_a_correctly_installed_verifier(tmp_path):
    fake_dev(tmp_path)
    fake_verifier(tmp_path)
    out = audit(tmp_path)
    assert out.returncode == 0, out.stdout + out.stderr
    for line in ("OK    release tree /opt/hyperchat-stepup", "OK    stepup.env holds only verifier settings",
                 "OK    verifier runs as hyperchat-stepup without network", "OK    verifier socket is hyperchat-stepup:hyperchat 0660",
                 "OK    only hyperchat-stepup maps to hyperchat_stepup"):
        assert any(o.startswith(line) for o in out.stdout.splitlines()), (line, out.stdout)


def _secret_in_verifier_env(root):
    with open(root / "etc/hyperchat-stepup/stepup.env", "a") as f:
        f.write("HYPERCHAT_DIDIT_API_KEY=not-a-real-key\n")


def _verifier_env_world_readable(root):
    (root / "etc/hyperchat-stepup/stepup.env").chmod(0o644)


def _verifier_code_group_writable(root):
    (root / "opt/hyperchat-stepup/releases/abc123/backend/app/stepup/server.py").chmod(0o660)


def _verifier_socket_open_to_its_own_group(root):
    path = root / "etc/systemd/system/hyperchat-stepup.socket"
    path.write_text(path.read_text().replace("SocketGroup=hyperchat\n", "SocketGroup=hyperchat-stepup\n"))


def _verifier_socket_world_writable(root):
    path = root / "etc/systemd/system/hyperchat-stepup.socket"
    path.write_text(path.read_text().replace("SocketMode=0660", "SocketMode=0666"))


def _verifier_with_network(root):
    path = root / "etc/systemd/system/hyperchat-stepup.service"
    path.write_text(path.read_text().replace("PrivateNetwork=yes\n", ""))


def _verifier_as_the_api_user(root):
    path = root / "etc/systemd/system/hyperchat-stepup.service"
    path.write_text(path.read_text().replace("User=hyperchat-stepup", "User=hyperchat"))


def _api_user_mapped_to_the_verifier_role(root):
    path = root / "etc/postgresql/15/restoretest/pg_ident.conf"
    path.write_text(path.read_text() + "hyperchat   hyperchat         hyperchat_stepup\n")


def _verifier_user_mapped_to_an_api_role(root):
    path = root / "etc/postgresql/15/restoretest/pg_ident.conf"
    path.write_text(path.read_text() + "hyperchat   hyperchat-stepup  hyperchat_app\n")


@needs_bash
@pytest.mark.parametrize("break_it,expected", [
    (_secret_in_verifier_env, "stepup.env holds only verifier settings"),
    (_verifier_env_world_readable, "stepup.env is"),
    (_verifier_code_group_writable, "release tree /opt/hyperchat-stepup"),
    (_verifier_socket_open_to_its_own_group, "verifier socket"), (_verifier_socket_world_writable, "verifier socket"),
    (_verifier_with_network, "verifier unit"), (_verifier_as_the_api_user, "verifier unit"),
    (_api_user_mapped_to_the_verifier_role, "only hyperchat-stepup maps to hyperchat_stepup"),
    (_verifier_user_mapped_to_an_api_role, "only hyperchat-stepup maps to hyperchat_stepup"),
])
def test_the_audit_fails_each_broken_verifier_boundary(tmp_path, break_it, expected):
    fake_dev(tmp_path)
    fake_verifier(tmp_path)
    break_it(tmp_path)
    out = audit(tmp_path)
    assert out.returncode == 1
    fails = [line for line in out.stdout.splitlines() if line.startswith("FAIL")]
    assert any(expected in line for line in fails), out.stdout
    assert "not-a-real-key" not in out.stdout + out.stderr  # names only, never values


def fake_processes(root: Path) -> None:
    """Alert delivery and the payment monitor installed next to the DEV API, correctly (0054, RG-1): each its own tree
    holding a copy of release abc123, its env file and its unit."""
    for user, unit_name, env_name in (("hyperchat-alerts", "hyperchat-alert-delivery", "alert-delivery.env"),
                                      ("hyperchat-paymonitor", "hyperchat-paymonitor", "paymonitor.env"),
                                      ("hyperchat-rates", "hyperchat-rates", "rates.env"),
                                      ("hyperchat-invscan", "hyperchat-invscan", "invscan.env"),  # 0077 (D2)
                                      ("hyperchat-ledger", "hyperchat-ledger-poster", "ledger-poster.env"),
                                      ("hyperchat-settle", "hyperchat-settlement-sync", "settlement-sync.env"),  # 0099
                                      ("hyperchat-stripemon", "hyperchat-paymonitor-stripe", "stripemon.env")):
        release = root / f"opt/{user}/releases/abc123"
        (release / "backend/app").mkdir(parents=True)
        (release / "backend/RELEASE").write_text("abc123\n")
        (release / "venv/bin").mkdir(parents=True)
        (release / "venv/bin/python").write_text("")
        link(root / f"opt/{user}/current", release)
        (root / f"etc/{user}").mkdir(parents=True)
        shutil.copy(DEPLOY / f"{env_name}.example", root / f"etc/{user}/{env_name}")
        shutil.copy(DEPLOY / f"systemd/{unit_name}.service", root / f"etc/systemd/system/{unit_name}.service")
        for path in [root / f"opt/{user}", *(root / f"opt/{user}").rglob("*"), root / f"etc/{user}",
                     root / f"etc/{user}/{env_name}", root / f"etc/systemd/system/{unit_name}.service"]:
            if not path.is_symlink():
                path.chmod(0o750 if path.is_dir() else 0o640)
    key = root / STRIPE_KEY  # 0088 (W8): the Stripe monitor's credential (LoadCredential in the unit itself)
    key.write_text("TEST-ONLY-not-a-key\n")
    key.chmod(0o600)


STRIPE_KEY = "etc/hyperchat-stripemon/stripe-monitor.key"


@needs_bash
def test_the_audit_skips_the_0054_processes_until_installed_then_passes_a_correct_install(tmp_path):
    fake_dev(tmp_path)
    out = audit(tmp_path)
    assert "OK    hyperchat-alert-delivery not installed (skipped)" in out.stdout
    assert "OK    hyperchat-paymonitor not installed (skipped)" in out.stdout
    assert "OK    hyperchat-rates not installed (skipped)" in out.stdout
    assert "OK    hyperchat-invscan not installed (skipped)" in out.stdout
    assert "OK    hyperchat-ledger-poster not installed (skipped)" in out.stdout
    assert "OK    hyperchat-settlement-sync not installed (skipped)" in out.stdout
    assert "OK    hyperchat-paymonitor-stripe not installed (skipped)" in out.stdout
    assert out.returncode == 0, out.stdout  # 0088: the stripemon pg_ident line passes without the user installed
    fake_processes(tmp_path)
    out = audit(tmp_path)
    assert out.returncode == 0, out.stdout + out.stderr
    for line in ("OK    release tree /opt/hyperchat-alerts", "OK    release tree /opt/hyperchat-paymonitor",
                 "OK    current -> /opt/hyperchat-alerts/releases/abc123",
                 "OK    hyperchat-alert-delivery runs as hyperchat-alerts from /opt/hyperchat-alerts",
                 "OK    hyperchat-settlement-sync runs as hyperchat-settle from /opt/hyperchat-settle",
                 "OK    hyperchat-paymonitor runs as hyperchat-paymonitor from /opt/hyperchat-paymonitor",
                 "OK    hyperchat-rates runs as hyperchat-rates from /opt/hyperchat-rates", "OK    rates.env is",
                 "OK    hyperchat-invscan runs as hyperchat-invscan from /opt/hyperchat-invscan", "OK    invscan.env is",
                 "OK    hyperchat-ledger-poster runs as hyperchat-ledger from /opt/hyperchat-ledger",
                 "OK    ledger-poster.env is",
                 "OK    hyperchat-alert-delivery has no supplementary group", "OK    paymonitor.env is",
                 "OK    hyperchat-paymonitor-stripe runs as hyperchat-stripemon from /opt/hyperchat-stripemon",
                 "OK    stripemon.env is", "OK    credential file /etc/hyperchat-stripemon/stripe-monitor.key is",
                 "OK    only hyperchat-paymonitor and hyperchat-stripemon map to hyperchat_paymonitor"):
        assert any(o.startswith(line) for o in out.stdout.splitlines()), (line, out.stdout)
    assert "TEST-ONLY-not-a-key" not in out.stdout + out.stderr


def _process_unit(root, name, old, new):
    path = root / f"etc/systemd/system/{name}.service"
    path.write_text(path.read_text().replace(old, new))


def _alerts_in_the_api_group(root):
    _process_unit(root, "hyperchat-alert-delivery", "Group=hyperchat-alerts\n",
                  "Group=hyperchat-alerts\nSupplementaryGroups=hyperchat\n")


def _alerts_from_the_api_tree(root):
    _process_unit(root, "hyperchat-alert-delivery", "/opt/hyperchat-alerts/", "/opt/hyperchat/")


def _monitor_as_the_api_user(root):
    _process_unit(root, "hyperchat-paymonitor", "User=hyperchat-paymonitor", "User=hyperchat")


def _monitor_runs_a_console_script(root):
    _process_unit(root, "hyperchat-paymonitor", "venv/bin/python -m app.paymonitor", "venv/bin/paymonitor")


def _stripe_monitor_as_the_paymonitor_user(root):  # 0088: it would read the Razorpay keys
    _process_unit(root, "hyperchat-paymonitor-stripe", "User=hyperchat-stripemon", "User=hyperchat-paymonitor")


def _stripe_monitor_with_the_razorpay_env(root):
    _process_unit(root, "hyperchat-paymonitor-stripe", "/etc/hyperchat-stripemon/stripemon.env",
                  "/etc/hyperchat-paymonitor/paymonitor.env")


def _stripe_key_group_readable(root):
    (root / STRIPE_KEY).chmod(0o640)


def _stripemon_mapped_to_another_role(root):
    ident = root / "etc/postgresql/15/restoretest/pg_ident.conf"
    ident.write_text(ident.read_text() + "hyperchat   hyperchat-stripemon hyperchat_readonly\n")


def _alerts_tree_missing(root):
    shutil.rmtree(root / "opt/hyperchat-alerts")


def _alerts_code_open_to_other(root):
    (root / "opt/hyperchat-alerts/releases/abc123/backend/RELEASE").chmod(0o644)


def _monitor_tree_group_writable(root):
    (root / "opt/hyperchat-paymonitor/releases/abc123/backend").chmod(0o770)


def _alerts_tree_open_to_other(root):
    (root / "opt/hyperchat-alerts").chmod(0o755)


def _alerts_current_outside_releases(root):
    (root / "opt/hyperchat-alerts/current").unlink()
    link(root / "opt/hyperchat-alerts/current", root / "opt/hyperchat/releases/abc123")  # the API's release


def _monitor_env_world_readable(root):
    (root / "etc/hyperchat-paymonitor/paymonitor.env").chmod(0o644)


def _alerts_env_missing(root):
    (root / "etc/hyperchat-alerts/alert-delivery.env").unlink()


@needs_bash
@pytest.mark.parametrize("break_it,expected", [
    (_alerts_in_the_api_group, "hyperchat-alert-delivery has no supplementary group"),
    (_alerts_from_the_api_tree, "hyperchat-alert-delivery unit:"),
    (_monitor_as_the_api_user, "hyperchat-paymonitor unit:"),
    (_monitor_runs_a_console_script, "hyperchat-paymonitor unit:"),
    (_alerts_tree_missing, "/opt/hyperchat-alerts missing"),
    (_alerts_code_open_to_other, "release tree /opt/hyperchat-alerts"),
    (_monitor_tree_group_writable, "release tree /opt/hyperchat-paymonitor"),
    (_alerts_tree_open_to_other, "/opt/hyperchat-alerts is"),
    (_alerts_current_outside_releases, "current does not point into /opt/hyperchat-alerts/releases/"),
    (_monitor_env_world_readable, "/etc/hyperchat-paymonitor/paymonitor.env is"),
    (_alerts_env_missing, "/etc/hyperchat-alerts/alert-delivery.env missing"),
    (_stripe_monitor_as_the_paymonitor_user, "hyperchat-paymonitor-stripe unit:"),
    (_stripe_monitor_with_the_razorpay_env, "hyperchat-paymonitor-stripe unit:"),
    (_stripe_key_group_readable, "credential file /etc/hyperchat-stripemon/stripe-monitor.key is"),
    (_stripemon_mapped_to_another_role, "only hyperchat-paymonitor and hyperchat-stripemon map to"),
])
def test_the_audit_fails_each_broken_0054_process_boundary(tmp_path, break_it, expected):
    fake_dev(tmp_path)
    fake_processes(tmp_path)
    break_it(tmp_path)
    out = audit(tmp_path)
    assert out.returncode == 1
    fails = [line for line in out.stdout.splitlines() if line.startswith("FAIL")]
    assert any(expected in line for line in fails), out.stdout


TOKEN_FILE = "etc/hyperchat-alerts/payment-alert-bot.token"
DROPIN = "etc/systemd/system/hyperchat-alert-delivery.service.d/payment-alert-bot.conf"


def fake_credential(root: Path) -> None:
    """The DEV alert bot's token as a systemd credential, installed correctly: the repo's drop-in (0644) and a
    root-only token file (0600; a placeholder, the audit only stats it)."""
    (root / DROPIN).parent.mkdir(parents=True)
    shutil.copy(DEPLOY / "systemd/hyperchat-alert-delivery.service.d/payment-alert-bot.conf", root / DROPIN)
    (root / DROPIN).chmod(0o644)
    (root / DROPIN).parent.chmod(0o755)
    (root / TOKEN_FILE).write_text("TEST-ONLY-not-a-token\n")
    (root / TOKEN_FILE).chmod(0o600)


@needs_bash
def test_the_audit_passes_a_root_only_alert_bot_credential(tmp_path):
    fake_dev(tmp_path)
    fake_processes(tmp_path)
    fake_credential(tmp_path)
    out = audit(tmp_path)
    assert out.returncode == 0, out.stdout + out.stderr
    assert any(line.startswith("OK    credential file /etc/hyperchat-alerts/payment-alert-bot.token is ")
               for line in out.stdout.splitlines()), out.stdout
    assert "OK    no writable directory on the way to /etc/hyperchat-alerts/payment-alert-bot.token" in out.stdout
    assert "TEST-ONLY-not-a-token" not in out.stdout + out.stderr


def _credential_group_readable(root):
    (root / TOKEN_FILE).chmod(0o640)


def _credential_missing(root):
    (root / TOKEN_FILE).unlink()


def _credential_a_symlink(root):
    (root / TOKEN_FILE).rename(root / "etc/hyperchat-alerts/elsewhere.token")
    (root / TOKEN_FILE).symlink_to("elsewhere.token")


def _credential_in_a_writable_directory(root):
    (root / "etc/hyperchat-alerts").chmod(0o770)


def _dropin_group_writable(root):
    (root / DROPIN).chmod(0o664)


def _credential_readable_by_its_user_before_any_drop_in(root):
    shutil.rmtree((root / DROPIN).parent)  # the token file is on the host before the drop-in: still audited
    (root / TOKEN_FILE).chmod(0o640)


@needs_bash
@pytest.mark.parametrize("break_it,expected", [
    (_credential_group_readable, "credential file /etc/hyperchat-alerts/payment-alert-bot.token is"),
    (_credential_missing, "missing or not a regular file"),
    (_credential_a_symlink, "missing or not a regular file"),
    (_credential_in_a_writable_directory, "no writable directory on the way to /etc/hyperchat-alerts/payment-alert"),
    (_dropin_group_writable, "hyperchat-alert-delivery.service.d drop-ins owned by"),
    (_credential_readable_by_its_user_before_any_drop_in,
     "credential file /etc/hyperchat-alerts/payment-alert-bot.token is"),
])
def test_the_audit_fails_each_broken_alert_bot_credential(tmp_path, break_it, expected):
    fake_dev(tmp_path)
    fake_processes(tmp_path)
    fake_credential(tmp_path)
    break_it(tmp_path)
    out = audit(tmp_path)
    assert out.returncode == 1
    fails = [line for line in out.stdout.splitlines() if line.startswith("FAIL")]
    assert any(expected in line for line in fails), out.stdout


@needs_bash
def test_the_audit_refuses_a_process_tree_in_another_group(tmp_path):
    fake_dev(tmp_path)
    fake_processes(tmp_path)
    out = audit(tmp_path, pgroup="hyperchat")  # e.g. the API's group: it would open the API's secrets to them
    assert out.returncode == 1
    assert any(line.startswith("FAIL  /opt/hyperchat-alerts is") and ":hyperchat 750)" in line
               for line in out.stdout.splitlines()), out.stdout
    assert any(line.startswith("FAIL  release tree /opt/hyperchat-paymonitor is group hyperchat")
               for line in out.stdout.splitlines()), out.stdout


def test_a_new_cluster_gets_utf8_and_c_utf8_never_the_callers_locale():
    # D-6: DEV's database on 15/restoretest is UTF8 / C.UTF-8; a C locale once gave a SQL_ASCII scratch cluster
    create = [line for line in read("postgres/setup_cluster.sh").splitlines() if line.strip().startswith("pg_createcluster")]
    assert len(create) == 1 and "--encoding=UTF8 --locale=C.UTF-8" in create[0] and "--data-checksums" in create[0]


def move_dev_cluster(root: Path) -> None:
    """The same correct DEV layout, with DEV's cluster at 17/hyperchat_dev (DEV's own PostgreSQL 17 host)."""
    old, new = root / "etc/postgresql/15/restoretest", root / "etc/postgresql/17/hyperchat_dev"
    new.parent.mkdir(parents=True)
    old.rename(new)
    new.parent.chmod(0o750)


@needs_bash
def test_the_audit_reads_devs_own_pg17_cluster_only_when_told(tmp_path, monkeypatch):
    base, moved = tmp_path / "vps", tmp_path / "own"
    for root in (base, moved):
        root.mkdir()
        fake_dev(root)
    move_dev_cluster(moved)
    today = audit(base)  # no setting: exactly today's audit
    monkeypatch.setenv("HYPERCHAT_DEV_CLUSTER", "17/hyperchat_dev")
    own = audit(moved)
    assert today.returncode == own.returncode == 0, own.stdout + own.stderr
    assert own.stdout.replace("17/hyperchat_dev", "15/restoretest") == today.stdout  # the same checks, its own files
    monkeypatch.delenv("HYPERCHAT_DEV_CLUSTER")
    unset = audit(moved)  # the PG17 layout without the setting looks for 15/restoretest and fails
    assert unset.returncode == 1 and "FAIL  /etc/postgresql/15/restoretest/pg_hba.conf or pg_ident.conf missing" in unset.stdout


@needs_bash
def test_the_ledger_poster_ident_check_runs_on_devs_own_pg17_cluster(tmp_path, monkeypatch):
    """0087 on 17/hyperchat_dev: the poster's ident row is checked in that cluster's map, and a wrong row fails it."""
    fake_dev(tmp_path)
    move_dev_cluster(tmp_path)
    monkeypatch.setenv("HYPERCHAT_DEV_CLUSTER", "17/hyperchat_dev")
    label = "only hyperchat-ledger maps to hyperchat_ledger_poster, and it to nothing else"
    out = audit(tmp_path)
    assert out.returncode == 0 and f"OK    {label}" in out.stdout.splitlines(), out.stdout
    ident = tmp_path / "etc/postgresql/17/hyperchat_dev/pg_ident.conf"
    ident.write_text(ident.read_text() + "hyperchat   hyperchat         hyperchat_ledger_poster\n")  # the API user
    out = audit(tmp_path)
    assert out.returncode == 1 and any(line.startswith(f"FAIL  {label}") for line in out.stdout.splitlines()), out.stdout


@needs_bash
@pytest.mark.parametrize("value", ["17/hyperchat", "18/hyperchat_dev", "15/hyperchat_dev", "", "17/hyperchat_dev "])
def test_the_audit_refuses_any_other_dev_cluster(tmp_path, monkeypatch, value):
    fake_dev(tmp_path)
    monkeypatch.setenv("HYPERCHAT_DEV_CLUSTER", value)
    out = audit(tmp_path)
    if value == "":  # empty = unset (the shell default): today's cluster
        assert out.returncode == 0, out.stdout
        return
    assert out.returncode == 2 and out.stdout == "" and "must be 15/restoretest or 17/hyperchat_dev" in out.stderr


@needs_bash
def test_the_audit_passes_a_correct_layout(tmp_path):
    fake_dev(tmp_path)
    out = audit(tmp_path)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "FAIL" not in out.stdout and "pg_ident maps hyperchat to" in out.stdout
    assert "OK    every symlink under /opt/hyperchat resolves" in out.stdout
    assert "OK    current -> /opt/hyperchat/releases/abc123" in out.stdout
    assert "OK    API socket unit is /run/hyperchat-api.sock root:www-data 0660" in out.stdout  # NV5-2
    assert "OK    /etc/systemd/system/hyperchat-api.service listens only on its socket" in out.stdout


def _group_writable_code(root):
    (root / RELEASE / "backend/app/main.py").chmod(0o660)


def _world_readable_code(root):
    (root / RELEASE / "backend/app/main.py").chmod(0o644)


def _current_outside_releases(root):
    (root / "opt/hyperchat/current").unlink()
    link(root / "opt/hyperchat/current", root / "etc")


def _outside_file(root, mode: int) -> Path:
    (root / "srv").mkdir(exist_ok=True)
    (root / "srv/hook.py").write_text("")
    (root / "srv/hook.py").chmod(mode)
    return root / "srv/hook.py"


def _symlink_to_writable_file_outside(root):
    """A release file that is a link to a file anyone can write, outside the protected tree."""
    link(root / RELEASE / "backend/app/hook.py", _outside_file(root, 0o666))


def _symlink_to_group_writable_file_outside(root):
    link(root / RELEASE / "backend/app/hook.py", _outside_file(root, 0o664))  # writable by the service group


def _symlink_to_other_writable_only_file(root):
    link(root / RELEASE / "backend/app/hook.py", _outside_file(root, 0o602))  # writable by "other" only


def _symlink_into_writable_directory(root):
    """The target file looks safe, but its directory is writable, so it can be swapped."""
    (root / "srv/shared").mkdir(parents=True)
    (root / "srv/shared/plugin.py").write_text("")
    (root / "srv/shared/plugin.py").chmod(0o640)
    (root / "srv/shared").chmod(0o1777)  # sticky does not help: whoever creates the new file owns it
    link(root / RELEASE / "backend/plugins", root / "srv/shared")


def _venv_python_retargeted(root):
    (root / RELEASE / "venv/bin/python3.14").unlink()
    link(root / RELEASE / "venv/bin/python3.14", _outside_file(root, 0o666))


def _dangling_symlink(root):
    link(root / RELEASE / "backend/app/later.py", root / "srv/not-yet.py")


def _writable_ancestor(root):
    (root / "opt").chmod(0o777)  # the service user could move /opt/hyperchat away and plant its own


def _other_writable_ancestor(root):
    (root / "opt").chmod(0o757)  # writable by "other" only


def _mount_point_inside(root):
    with open(root / "mountinfo", "a") as f:
        f.write(f"40 22 0:50 / {root / RELEASE / 'backend'} rw - tmpfs tmpfs rw\n")


def _safe_linked_dir(root) -> Path:
    """A directory outside the release, safe by itself, that the release links to (backend/vendor -> /srv/lib)."""
    lib = root / "srv/lib"
    lib.mkdir(parents=True)
    (lib / "vendored.py").write_text("")
    for path in (root / "srv", lib, lib / "vendored.py"):
        path.chmod(0o750 if path.is_dir() else 0o640)
    link(root / RELEASE / "backend/vendor", lib)
    return lib


@needs_bash
def test_the_audit_accepts_a_safe_directory_reached_through_a_symlink(tmp_path):
    fake_dev(tmp_path)
    _safe_linked_dir(tmp_path)
    out = audit(tmp_path)
    assert out.returncode == 0, out.stdout
    assert "OK    every directory reached through a symlink" in out.stdout


@needs_bash
def test_a_failing_traversal_tool_never_passes(tmp_path):
    """namei that prints nothing and fails (broken, killed, missing library) must not read as "no problem"."""
    fake_dev(tmp_path / "root")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "namei").write_text("#!/bin/sh\nexit 1\n")
    (bin_dir / "namei").chmod(0o755)
    os.environ["PATH"], saved = f"{bin_dir}:{os.environ['PATH']}", os.environ["PATH"]
    try:
        out = audit(tmp_path / "root")
    finally:
        os.environ["PATH"] = saved
    assert out.returncode == 1
    fails = [line for line in out.stdout.splitlines() if line.startswith("FAIL")]
    assert any("no writable directory on the way to /opt/hyperchat" in line and "[exit 1]" in line for line in fails)
    assert any(LINKS in line for line in fails), out.stdout


def _writable_file_in_linked_dir(root):
    (_safe_linked_dir(root) / "vendored.py").chmod(0o666)  # the link and the directory look fine; the code does not


def _writable_subdir_in_linked_dir(root):
    (_safe_linked_dir(root) / "plugins").mkdir(mode=0o777)
    (root / "srv/lib/plugins").chmod(0o777)


def _nested_link_escape(root):
    """A link inside the linked directory leads on to a writable file elsewhere."""
    lib = _safe_linked_dir(root)
    (root / "srv/evil").mkdir(mode=0o750)
    (root / "srv/evil/hook.py").write_text("")
    (root / "srv/evil/hook.py").chmod(0o666)
    link(lib / "hook.py", root / "srv/evil/hook.py")


def _nested_directory_escape(root):
    """Two levels: the linked directory links to another directory that holds writable code."""
    lib = _safe_linked_dir(root)
    deeper = root / "srv/deeper"
    deeper.mkdir(mode=0o750)
    (deeper / "inner.py").write_text("")
    (deeper / "inner.py").chmod(0o646)  # writable by "other" only
    link(lib / "more", deeper)


def _symlink_loop(root):
    app = root / RELEASE / "backend/app"
    (app / "a.py").symlink_to("b.py")
    (app / "b.py").symlink_to("a.py")


def _directory_cycle_in_release(root):
    (root / RELEASE / "backend/self").symlink_to(".")


def _directory_cycle_outside(root):
    link(_safe_linked_dir(root) / "up", root / "srv")  # /srv/lib/up -> /srv, which contains /srv/lib


def _mount_in_linked_dir(root):
    lib = _safe_linked_dir(root)
    with open(root / "mountinfo", "a") as f:
        f.write(f"41 22 0:51 / {lib / 'cache'} rw - tmpfs tmpfs rw\n")


def _world_readable_env(root):
    (root / "etc/hyperchat/api.env").chmod(0o644)


def _unit_as_root(root):
    path = root / "etc/systemd/system/hyperchat-worker.service"
    path.write_text(path.read_text().replace("User=hyperchat", "User=root"))


def _hba(root) -> Path:
    return root / "etc/postgresql/15/restoretest/pg_hba.conf"


def _hba_missing_auth(root):
    _hba(root).write_text(_hba(root).read_text().replace(",hyperchat_auth", ""))


def _hba_rule_below_generic(root):
    _hba(root).write_text(GENERIC + WANT + "\n")


def _hba_shadowed_by_a_role_rule(root):
    _hba(root).write_text("local all hyperchat_auth md5\n" + _hba(root).read_text())


def _hba_two_rules(root):
    _hba(root).write_text(_hba(root).read_text() + STALE + "\n")


def _hba_include(root):
    _hba(root).write_text("include_dir conf.d\n" + _hba(root).read_text())


def _hba_without_terminal_rules(root):
    _hba(root).write_text("".join(line + "\n" for line in _hba(root).read_text().splitlines() if line not in TERMINAL))


def _hba_rule_after_the_terminal_rules(root):
    _hba(root).write_text(_hba(root).read_text() + "local all all trust\n")


def _hba_continuation(root):
    _hba(root).write_text("local all \\\n  all peer\n" + _hba(root).read_text())


def _ident_extra_role(root):
    path = root / "etc/postgresql/15/restoretest/pg_ident.conf"
    path.write_text(path.read_text() + "hyperchat   hyperchat         hyperchat_migrator\n")


def _ident_maps_prod_user(root):
    path = root / "etc/postgresql/15/restoretest/pg_ident.conf"
    path.write_text(path.read_text() + "hyperchat   hyperchat-prod    hyperchat_app\n")


def _api_socket_missing(root):  # NV5-2: the API would still be on loopback TCP
    (root / "etc/systemd/system/hyperchat-api.socket").unlink()


def _api_socket_world_connectable(root):
    path = root / "etc/systemd/system/hyperchat-api.socket"
    path.write_text(path.read_text().replace("SocketMode=0660", "SocketMode=0666"))


def _api_socket_in_service_group(root):
    path = root / "etc/systemd/system/hyperchat-api.socket"
    path.write_text(path.read_text().replace("SocketGroup=www-data", "SocketGroup=hyperchat"))


def _api_unit_back_on_tcp(root):
    path = root / "etc/systemd/system/hyperchat-api.service"
    path.write_text(path.read_text().replace("--fd 3", "--host 127.0.0.1 --port 8000"))


LINKS = "every symlink under /opt/hyperchat"
LINKED = "every directory reached through a symlink"
TAKES_EFFECT = "pg_hba HyperChat rule takes effect"


@needs_bash
@pytest.mark.parametrize("break_it,expected", [
    (_group_writable_code, "release tree"), (_world_readable_code, "release tree"),
    (_current_outside_releases, "current does not point"),
    (_symlink_to_writable_file_outside, LINKS), (_symlink_to_group_writable_file_outside, LINKS),
    (_symlink_to_other_writable_only_file, LINKS), (_symlink_into_writable_directory, LINKS),
    (_venv_python_retargeted, LINKS), (_dangling_symlink, LINKS),
    (_writable_ancestor, "no writable directory on the way to /opt/hyperchat"),
    (_other_writable_ancestor, "no writable directory on the way to /opt/hyperchat"),
    (_mount_point_inside, "no mount point inside"),
    (_writable_file_in_linked_dir, LINKED), (_writable_subdir_in_linked_dir, LINKED),
    (_nested_link_escape, LINKS), (_nested_directory_escape, LINKED),
    (_symlink_loop, LINKS), (_directory_cycle_in_release, LINKS), (_directory_cycle_outside, LINKS),
    (_mount_in_linked_dir, "no mount point inside"),
    (_world_readable_env, "api.env is"), (_unit_as_root, "hyperchat-worker runs as 'root'"),
    (_hba_missing_auth, "missing: hyperchat_auth"), (_hba_rule_below_generic, TAKES_EFFECT),
    (_hba_shadowed_by_a_role_rule, TAKES_EFFECT), (_hba_two_rules, TAKES_EFFECT), (_hba_include, TAKES_EFFECT),
    (_hba_continuation, TAKES_EFFECT),
    (_hba_without_terminal_rules, "terminal reject rules"), (_hba_rule_after_the_terminal_rules, "terminal reject rules"),
    (_ident_extra_role, "pg_ident maps hyperchat to"), (_ident_maps_prod_user, "never maps hyperchat-prod"),
    (_api_socket_missing, "still listens on loopback TCP"), (_api_socket_world_connectable, "API socket unit:"),
    (_api_socket_in_service_group, "API socket unit:"), (_api_unit_back_on_tcp, "listens only on its socket"),
])
def test_the_audit_fails_each_broken_boundary(tmp_path, break_it, expected):
    fake_dev(tmp_path)
    break_it(tmp_path)
    out = audit(tmp_path)
    assert out.returncode == 1
    assert any(line.startswith("FAIL") and expected in line for line in out.stdout.splitlines()), out.stdout


# ── database reach (security audit run-4: pg_hba "database all") ───────────────
def test_the_isolation_audit_checks_each_environments_database_acl_against_its_own_database():
    script = (DEPLOY / "check_isolation.sh").read_text()
    assert "PGPORT=5433; OWN_DB=hyperchat_dev" in script and "PGPORT=5432; OWN_DB=hyperchat" in script
    api = {f: dict(line.split("=", 1) for line in read(f).splitlines() if line and not line.startswith("#"))
           for f in ("api.env.example", "api.env.production.example")}
    assert (api["api.env.example"]["HYPERCHAT_DB_PORT"], api["api.env.example"]["HYPERCHAT_DB_NAME"]) == (
        "5433", "hyperchat_dev")
    assert (api["api.env.production.example"]["HYPERCHAT_DB_PORT"],
            api["api.env.production.example"]["HYPERCHAT_DB_NAME"]) == ("5432", "hyperchat")
    assert 'check "no non-superuser login role (HyperChat or legacy) can connect to another database' in script
    assert "has_database_privilege(r.rolname, d.datname, 'CONNECT')" in script


def test_the_foreign_database_audit_covers_every_login_role_not_a_fixed_list():
    # Security audit run-5 (4.2): the generic "local all all peer" rule lets a service OS user log in as a role of its
    # own name (the legacy role "hyperchat" on DEV, CONNECT on hyperchat_restore_test). The audit must select every
    # non-superuser LOGIN role from pg_roles; only the root-mapped migrator is exempt, and nothing else is whitelisted.
    script = (DEPLOY / "check_isolation.sh").read_text()
    body = script.split("foreign_db_reach() {", 1)[1].split("\n}", 1)[0]
    assert "r.rolcanlogin AND NOT r.rolsuper" in body and "r.rolname <> 'hyperchat_migrator'" in body
    assert "LOGIN_ROLES" not in body and "rolname IN" not in body  # no fixed role list
    assert body.count("<>") == 1  # no other role is exempt (no ETL-source whitelist)
    acl = read("postgres/narrow_database_acl.sh")
    gate = acl.split("reach() {", 1)[1].split("\n}", 1)[0]
    assert "roles_sql" in gate  # the R2 commit gate stays on the runtime roles (R2 keeps hyperchat's CONNECT)
    assert "login_reach" in acl and "rolcanlogin AND NOT rolsuper" in acl  # R0 reports every login role
    # N7 (behaviour: tests/e2e/narrow_database_acl_check.sh): R2b revokes the legacy role's own CONNECT and commits only
    # when check_isolation.sh's rule holds (no non-superuser login role but the migrator reaches the database).
    r2b = acl.split("--apply-r2b)", 1)[1].split(";;", 1)[0]
    assert "REVOKE CONNECT, TEMPORARY ON DATABASE" in r2b and "FROM hyperchat'" in r2b
    assert "$LOGIN_REACH_SQL INTO r" in r2b and "RAISE EXCEPTION" in r2b and r2b.index("BEGIN;") < r2b.index("COMMIT;")
    reach_sql = acl.split('LOGIN_REACH_SQL="', 1)[1].split('"', 1)[0]
    assert "rolcanlogin AND NOT rolsuper" in reach_sql and "rolname <> 'hyperchat_migrator'" in reach_sql
    assert reach_sql.count("<>") == 1  # the same single exemption as check_isolation.sh
    # The runtime roles come from roles.sql (the copied list had lost hyperchat_payrecovery).
    assert 'RUNTIME="hyperchat_' not in acl and 'ROLES_SQL="$(dirname "$0")/roles.sql"' in acl


@needs_bash
@pytest.mark.parametrize("args", [("5433", "hyperchat_dev"), ("5432", "hyperchat"), ("5433", "postgres"),
                                  ("5433", "template1"), ("x", "hyperchat_restore_test"), ("5433", "bad-name"),
                                  ("5433", "hyperchat_restore_test", "--apply-everything")])
def test_the_acl_narrowing_script_refuses_hyperchat_and_system_databases_and_bad_arguments(args):
    r = subprocess.run(["bash", str(DEPLOY / "postgres/narrow_database_acl.sh"), *args], capture_output=True,
                       text=True)
    assert r.returncode == 2 and r.stdout == "", (r.stdout, r.stderr)  # refused before touching anything (or root)


# ── DEV website on Oracle (deploy/README.md "DEV website on Oracle") ─────────────────────────────────────────────────

FRONTEND_APPS = {"web": 3000, "admin": 3001, "agency": 3003}
FRONTEND_SETTINGS = {"web": {"HYPERCHAT_MEDIA_BASE_URL", "HYPERCHAT_REVALIDATE_SECRET", "WEB_HOST_MAP"},
                     "admin": {"ADMIN_HOSTS"}, "agency": {"AGENCY_HOSTS", "INVOICE_UPLOAD_ORIGIN"}}
BACKEND_ENV_EXAMPLES = ["api.env.example", "api.env.production.example", "stepup.env.example",
                        "stepup.env.production.example", "alert-delivery.env.example", "paymonitor.env.example",
                        "rates.env.example", "invscan.env.example"]
# Paths a website process must never see (the unit's InaccessiblePaths).
FRONTEND_HIDDEN = {"/etc/hyperchat", "/opt/hyperchat", "/run/hyperchat-api.sock", "/run/hyperchat-stepup.sock",
                   "/run/postgresql", "/var/lib/postgresql", "/etc/postgresql", "/var/backups", "/etc/letsencrypt",
                   "/etc/nginx", "/var/lib/hyperchat-kyc"}


def env_names(text: str) -> set[str]:
    """Setting names in an env file or example, commented-out ones included."""
    return set(re.findall(r"^\s*#?\s*([A-Z][A-Z0-9_]+)=", text, re.M))


def unit_section(rel: str, section: str) -> dict[str, str]:
    text = re.sub(r"\\\n\s*", " ", read(rel))
    body = text.split(f"[{section}]", 1)[1].split("\n[", 1)[0]
    return dict(line.split("=", 1) for line in body.splitlines() if "=" in line and not line.lstrip().startswith("#"))


def unit_environment(rel: str) -> dict[str, str]:
    """The Environment= assignments of a unit (quoted values joined), as systemd reads them."""
    import shlex
    out: dict[str, str] = {}
    for value in re.findall(r"^Environment=(.+)$", read(rel), re.M):
        for item in shlex.split(value):
            key, _, val = item.partition("=")
            out[key] = val
    return out


def assert_loopback_bind(env: dict[str, str], where: str) -> None:
    """The Next.js servers listen on IPv4 loopback: ipv4first prefers 127.0.0.1 when localhost has both addresses, and
    the install's `ss -ltn` hard stop catches any other case (deploy/README.md). Bound to the literal 127.0.0.1 the
    web app's proxy rewrites to a host its map does not know (auth, dashboard and overlay answer 404, checked
    2026-12-09), so the bind name stays `localhost` and Node is told to resolve it IPv4 first (127.0.0.1)."""
    assert env.get("HOSTNAME") == "localhost", (where, env.get("HOSTNAME"))  # never 0.0.0.0, ::, * or a public name
    assert "--dns-result-order=ipv4first" in env.get("NODE_OPTIONS", "").split(), where
    assert "HOST" not in env and not re.search(r"(0\.0\.0\.0|::|\*)", env.get("HOSTNAME", "")), where


@pytest.mark.parametrize("bad", ["0.0.0.0", "::", "*", "::1", "api.quicktestspace.site", "10.0.0.5", ""])
def test_the_bind_check_refuses_every_non_loopback_address(bad):
    good = {"HOSTNAME": "localhost", "NODE_OPTIONS": "--max-old-space-size=512 --dns-result-order=ipv4first"}
    assert_loopback_bind(good, "control")
    with pytest.raises(AssertionError):
        assert_loopback_bind({**good, "HOSTNAME": bad}, bad)
    with pytest.raises(AssertionError):  # without ipv4first, localhost may resolve to ::1 (a container's /etc/hosts)
        assert_loopback_bind({**good, "NODE_OPTIONS": "--max-old-space-size=512"}, "no ipv4first")


@pytest.mark.parametrize("svc,shift", [("hyperchat", 0), ("hyperchat-prod", 100)])  # production: 3100, 3101, 3103
@pytest.mark.parametrize("app,port", FRONTEND_APPS.items())
def test_each_website_app_runs_hardened_in_the_frontend_slice(app, port, svc, shift):
    user = f"{svc}-{app}"
    u, api = unit(f"systemd/{user}.service"), unit(f"systemd/{svc}-api.service")
    assert (u["User"], u["Group"]) == (user, user) and u["Slice"] == f"{svc}-frontend.slice"
    # the API unit's hardening, key for key; never MemoryDenyWriteExecute (Node's JIT)
    for key in ("NoNewPrivileges", "PrivateTmp", "PrivateDevices", "ProtectSystem", "ProtectHome",
                "ProtectKernelTunables", "ProtectKernelModules", "ProtectKernelLogs", "ProtectControlGroups",
                "ProtectClock", "ProtectHostname", "RestrictAddressFamilies", "RestrictNamespaces", "RestrictRealtime",
                "RestrictSUIDSGID", "LockPersonality", "SystemCallArchitectures", "CapabilityBoundingSet",
                "AmbientCapabilities", "UMask"):
        assert u[key] == api[key], (app, key)
    assert "MemoryDenyWriteExecute" not in u
    assert int(u["OOMScoreAdjust"]) > 0 and u["MemoryMax"].endswith("M")  # ended before the backend and PostgreSQL
    assert u["Restart"] == "on-failure" and "SupplementaryGroups" not in u
    start = unit_section(f"systemd/{user}.service", "Unit")
    assert int(start["StartLimitBurst"]) <= 5 and int(start["StartLimitIntervalSec"]) >= 300  # no restart loop
    assert u["ExecStart"] == f"/opt/hyperchat-node/current/bin/node /opt/{user}/current/apps/{app}/server.js"
    assert u["WorkingDirectory"] == f"/opt/{user}/current/apps/{app}"
    env = unit_environment(f"systemd/{user}.service")
    assert env["PORT"] == str(port + shift) and env["NODE_ENV"] == "production"
    assert_loopback_bind(env, app)  # loopback only; nginx is the only way in
    assert u["EnvironmentFile"] == f"-/etc/{user}/{app}.env"
    assert u["CacheDirectory"] == user
    assert u["CacheDirectoryMode"] == "0700"  # the other apps' users cannot list or read it (systemd default: 0755)
    assert u["BindPaths"] == f"/var/cache/{user}:/opt/{user}/current/apps/{app}/.next/cache"
    hidden = {p.lstrip("-") for p in u["InaccessiblePaths"].split()}
    assert FRONTEND_HIDDEN <= hidden, FRONTEND_HIDDEN - hidden
    if svc == "hyperchat-prod":  # production hides its own backend as well, every process of the ident map included
        users = set(re.findall(r"^hyperchat\s+(hyperchat-prod\S*)", read("postgres/pg_ident.production.conf"), re.M))
        assert len(users) > 5 and {f"/{d}/{x}" for d in ("etc", "opt") for x in users} <= hidden
        assert {"/run/hyperchat-prod-api.sock", "/run/hyperchat-prod-stepup.sock"} <= hidden
    assert {f"/opt/{svc}-{o}" for o in FRONTEND_APPS if o != app} <= hidden  # not the other apps' trees either
    assert f"/opt/{user}" not in hidden and "/opt/hyperchat-node" not in hidden


@pytest.mark.parametrize("svc", ["hyperchat", "hyperchat-prod"])
def test_the_frontend_slice_caps_all_three_apps_below_the_backend(svc):
    s = unit_section(f"systemd/{svc}-frontend.slice", "Slice")
    mb = lambda v: int(v.rstrip("M"))  # noqa: E731
    assert int(s["CPUQuota"].rstrip("%")) <= 100  # at most one of the host's two CPUs
    assert int(s["CPUWeight"]) < 100  # below every backend unit (default weight 100)
    assert mb(s["MemoryHigh"]) < mb(s["MemoryMax"]) <= 1536 and mb(s["MemorySwapMax"]) <= 512
    assert 0 < int(s["TasksMax"]) <= 1024
    apps = sum(mb(unit(f"systemd/{svc}-{a}.service")["MemoryMax"]) for a in FRONTEND_APPS)
    assert apps <= mb(s["MemoryMax"])  # the per-app caps fit inside the shared one


def test_no_website_env_or_unit_names_a_database_setting_or_a_backend_secret():
    backend = set().union(*(env_names(read(rel)) for rel in BACKEND_ENV_EXAMPLES))
    for app in FRONTEND_APPS:
        names = env_names(read(f"{app}.env.example"))
        assert names == FRONTEND_SETTINGS[app], app
        unit_text = read(f"systemd/hyperchat-{app}.service") + read(f"systemd/hyperchat-prod-{app}.service")
        names |= set(re.findall(r"\b([A-Z][A-Z0-9_]{2,})=", unit_text))
        assert not names & backend, (app, names & backend)
        assert not [n for n in names if re.search(r"DB|DATABASE|PG|POSTGRES|RAZORPAY|STRIPE|DIDIT|RESEND|SMTP|PUSHER|R2_|"
                                                   r"ACCESS_KEY|PRIVATE|PASSWORD|TOKEN", n)], (app, names)
        # the one secret: the page-refresh route's own, never a backend name (the worker's is ..._FRONTEND_...)
        assert [n for n in names if "SECRET" in n] in ([], ["HYPERCHAT_REVALIDATE_SECRET"])
    script = read("check_isolation.sh")
    for app, settings in FRONTEND_SETTINGS.items():  # the audit enforces the same lists on the server
        assert set(re.search(rf'FRONTEND_SETTINGS_{app}="([^"]*)"', script).group(1).split()) == settings


def fake_frontend(root: Path, app: str = "web", svc: str = "hyperchat") -> None:
    """One website app installed correctly next to the environment's API: its tree, unit, slice and env file."""
    user = f"{svc}-{app}"
    release = root / f"opt/{user}/releases/abc123"
    (release / f"apps/{app}/.next/cache").mkdir(parents=True)
    (release / f"apps/{app}/server.js").write_text("")
    (release / "RELEASE").write_text("abc123\n")
    link(root / f"opt/{user}/current", release)
    (root / f"etc/{user}").mkdir(parents=True)
    (root / f"etc/{user}/{app}.env").write_text("HYPERCHAT_MEDIA_BASE_URL=https://example.invalid/bucket\n")
    shutil.copy(DEPLOY / f"systemd/{user}.service", root / f"etc/systemd/system/{user}.service")
    shutil.copy(DEPLOY / f"systemd/{svc}-frontend.slice", root / f"etc/systemd/system/{svc}-frontend.slice")
    for path in [root / f"opt/{user}", *(root / f"opt/{user}").rglob("*"), root / f"etc/{user}",
                 root / f"etc/{user}/{app}.env", root / f"etc/systemd/system/{user}.service",
                 root / f"etc/systemd/system/{svc}-frontend.slice"]:
        if not path.is_symlink():
            path.chmod(0o750 if path.is_dir() else 0o640)


def frontend_audit(root: Path, env_name: str = "dev") -> subprocess.CompletedProcess:
    import grp
    os.environ["HYPERCHAT_CHECK_FGROUP"] = grp.getgrgid(os.getgid()).gr_name
    try:
        return audit(root, env_name=env_name)
    finally:
        del os.environ["HYPERCHAT_CHECK_FGROUP"]


@needs_bash
def test_the_audit_skips_the_website_until_installed_then_passes_a_correct_install(tmp_path):
    fake_dev(tmp_path)
    out = audit(tmp_path)
    for app in FRONTEND_APPS:
        assert f"OK    hyperchat-{app} not installed (skipped)" in out.stdout
    fake_frontend(tmp_path)
    out = frontend_audit(tmp_path)
    assert out.returncode == 0, out.stdout + out.stderr
    for line in ("OK    hyperchat-web runs as hyperchat-web in hyperchat-frontend.slice from /opt/hyperchat-web",
                 "OK    hyperchat-web is ended before the backend", "OK    hyperchat-web hides the backend's files",
                 "OK    web.env names only web's settings", "OK    pg_ident never maps hyperchat-web",
                 "OK    hyperchat-frontend.slice sets CPUQuota", "OK    current -> /opt/hyperchat-web/releases/abc123"):
        assert any(o.startswith(line) for o in out.stdout.splitlines()), (line, out.stdout)


@needs_bash
def test_the_audit_checks_the_production_website_too(tmp_path):
    fake_prod(tmp_path)
    out = frontend_audit(tmp_path, "prod")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "OK    hyperchat-prod-web not installed (skipped)" in out.stdout
    fake_frontend(tmp_path, svc="hyperchat-prod")
    out = frontend_audit(tmp_path, "prod")
    assert out.returncode == 0, out.stdout + out.stderr
    for line in ("hyperchat-prod-web runs as hyperchat-prod-web in hyperchat-prod-frontend.slice from /opt/hyperchat-prod-web",
                 "hyperchat-prod-web hides the backend's files", "pg_ident never maps hyperchat-prod-web",
                 "hyperchat-prod-frontend.slice sets CPUQuota"):
        assert any(o.startswith(f"OK    {line}") for o in out.stdout.splitlines()), (line, out.stdout)
    p = tmp_path / "etc/systemd/system/hyperchat-prod-web.service"
    p.write_text(p.read_text().replace("-/run/hyperchat-prod-api.sock ", ""))  # the production API's socket in sight
    out = frontend_audit(tmp_path, "prod")
    assert out.returncode == 1 and "FAIL  hyperchat-prod-web hides the backend's files" in out.stdout, out.stdout


def _web_env_with_a_database_setting(root):
    (root / "etc/hyperchat-web/web.env").write_text("HYPERCHAT_DB_PASSWORD=x\n")


def _web_unit_sees_postgres(root):
    p = root / "etc/systemd/system/hyperchat-web.service"
    p.write_text(p.read_text().replace(" -/run/postgresql", ""))


def _web_unit_not_sacrificed_first(root):
    p = root / "etc/systemd/system/hyperchat-web.service"
    p.write_text(p.read_text().replace("OOMScoreAdjust=500", "OOMScoreAdjust=0"))


def _web_outside_the_slice(root):
    p = root / "etc/systemd/system/hyperchat-web.service"
    p.write_text(p.read_text().replace("Slice=hyperchat-frontend.slice", "Slice=system.slice"))


def _slice_without_cpu_quota(root):
    p = root / "etc/systemd/system/hyperchat-frontend.slice"
    p.write_text(p.read_text().replace("CPUQuota=100%", ""))


def _web_mapped_to_a_database_role(root):
    p = root / "etc/postgresql/15/restoretest/pg_ident.conf"
    p.write_text(p.read_text() + "hyperchat hyperchat-web hyperchat_readonly\n")


def _web_tree_open_to_other(root):
    (root / "opt/hyperchat-web/releases/abc123/apps/web/server.js").chmod(0o644)


@needs_bash
@pytest.mark.parametrize("break_it,expected", [
    (_web_env_with_a_database_setting, "web.env names only web's settings"),
    (_web_unit_sees_postgres, "hyperchat-web hides the backend's files"),
    (_web_unit_not_sacrificed_first, "hyperchat-web OOMScoreAdjust"),
    (_web_outside_the_slice, "hyperchat-web unit:"),
    (_slice_without_cpu_quota, "hyperchat-frontend.slice has no CPUQuota"),
    (_web_mapped_to_a_database_role, "pg_ident never maps hyperchat-web"),
    (_web_tree_open_to_other, "release tree /opt/hyperchat-web"),
])
def test_the_audit_fails_each_broken_website_boundary(tmp_path, break_it, expected):
    fake_dev(tmp_path)
    fake_frontend(tmp_path)
    break_it(tmp_path)
    out = frontend_audit(tmp_path)
    assert out.returncode == 1 and any(o.startswith(f"FAIL  {expected}") for o in out.stdout.splitlines()), out.stdout


# Read only at build time (next.config.ts), by every runtime, or inlined at build time: never in a runtime env file.
NOT_RUNTIME = {"NODE_ENV", "VERCEL_ENV"}
# Allowed before its code is on main: the page-refresh route (docs/frontend-revalidation.md), not merged yet.
PENDING = {"web": {"HYPERCHAT_REVALIDATE_SECRET"}, "admin": set(), "agency": set()}


@pytest.mark.parametrize("app", FRONTEND_APPS)
def test_each_website_apps_runtime_settings_equal_its_allowed_list(app):
    """The names an app reads from process.env at run time are exactly its env file's names (and the audit's list)."""
    src = REPO / f"frontend/apps/{app}"
    if not src.is_dir():
        pytest.skip(f"apps/{app} is not on this branch yet")
    read_names = set()
    for f in [*src.rglob("*.ts"), *src.rglob("*.tsx")]:
        if "node_modules" in f.parts or ".next" in f.parts or f.name == "next.config.ts" or ".test." in f.name:
            continue
        read_names |= set(re.findall(r"process\.env\.([A-Z][A-Z0-9_]*)", f.read_text(encoding="utf-8")))
    runtime = {n for n in read_names if n not in NOT_RUNTIME and not n.startswith("NEXT_PUBLIC_")}
    assert runtime | PENDING[app] == FRONTEND_SETTINGS[app], (app, runtime)
