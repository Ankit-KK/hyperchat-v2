"""Production infrastructure files (deploy/): separated from DEV, no secrets, same hardening.

Static checks only; nginx syntax and the production rate-limit behaviour are exercised by
tests/e2e/nginx_ratelimit_check.sh (CI job "Deployment configuration").
"""

import re
from pathlib import Path

import pytest

from app.core.config import Settings

REPO = Path(__file__).resolve().parents[2]
DEPLOY = REPO / "deploy"
PROD_FILES = ["systemd/hyperchat-prod-api.service", "systemd/hyperchat-prod-worker.service",
              "systemd/hyperchat-prod-cleanup.service",
              "systemd/hyperchat-prod-cleanup.timer", "nginx/api.hyperchat.space.conf",
              "nginx/api.hyperchat.space.acme.conf", "nginx/snippets/hyperchat-prod-public-limit-zone.conf",
              "nginx/snippets/hyperchat-prod-public-limit.conf", "postgres/pg_ident.production.conf",
              "api.env.production.example", "systemd/hyperchat-prod-settlement-sync.service",
              "systemd/hyperchat-prod-settlement-sync.timer"]
DEV_FILES = ["systemd/hyperchat-api.service", "systemd/hyperchat-worker.service", "systemd/hyperchat-cleanup.service",
             "systemd/hyperchat-cleanup.timer",
             "nginx/api.quicktestspace.site.conf", "nginx/snippets/hyperchat-public-limit-zone.conf",
             "nginx/snippets/hyperchat-public-limit.conf", "postgres/pg_ident.conf", "api.env.example"]


def read(rel: str) -> str:
    return (DEPLOY / rel).read_text()


def unit(rel: str) -> dict[str, str]:
    """[Service] key -> value of a systemd unit (continuation lines joined)."""
    text = re.sub(r"\\\n\s*", " ", read(rel))
    section, out = None, {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[Service]" and "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            out[key] = value
    return out


# ── systemd ─────────────────────────────────────────────────────────────────────

CHANGED = {"User", "Group", "WorkingDirectory", "EnvironmentFile", "ExecStart"}


@pytest.mark.parametrize("prod,dev", [("systemd/hyperchat-prod-api.service", "systemd/hyperchat-api.service"),
                                      ("systemd/hyperchat-prod-worker.service", "systemd/hyperchat-worker.service"),
                                      ("systemd/hyperchat-prod-cleanup.service", "systemd/hyperchat-cleanup.service")])
def test_production_units_differ_from_dev_only_in_user_paths_env_and_port(prod, dev):
    p, d = unit(prod), unit(dev)
    assert set(p) == set(d)
    assert {k: v for k, v in p.items() if k not in CHANGED} == {k: v for k, v in d.items() if k not in CHANGED}
    assert (p["User"], p["Group"]) == ("hyperchat-prod", "hyperchat-prod")
    assert (d["User"], d["Group"]) == ("hyperchat", "hyperchat")
    assert p["WorkingDirectory"] == "/opt/hyperchat-prod/current/backend"
    assert p["EnvironmentFile"] == "/etc/hyperchat-prod/api.env"
    assert d["WorkingDirectory"] == "/opt/hyperchat/current/backend" and d["EnvironmentFile"] == "/etc/hyperchat/api.env"
    assert p["ExecStart"].startswith("/opt/hyperchat-prod/current/venv/bin/")
    assert p["ExecStart"].replace("/opt/hyperchat-prod/", "/opt/hyperchat/") == d["ExecStart"]  # same flags (fd 3)


@pytest.mark.parametrize("rel", ["systemd/hyperchat-prod-api.service", "systemd/hyperchat-prod-worker.service"])
def test_hardening_is_kept(rel):
    p = unit(rel)
    for key, value in {"NoNewPrivileges": "yes", "ProtectSystem": "strict", "ProtectHome": "yes", "PrivateTmp": "yes",
                       "PrivateDevices": "yes", "CapabilityBoundingSet": "", "AmbientCapabilities": "",
                       "RestrictNamespaces": "yes", "RestrictSUIDSGID": "yes", "ProtectKernelModules": "yes",
                       "ProtectKernelTunables": "yes", "SystemCallArchitectures": "native", "UMask": "0077",
                       "MemoryMax": "1G"}.items():
        assert p[key] == value, (rel, key)
    assert set(p["RestrictAddressFamilies"].split()) == {"AF_INET", "AF_INET6", "AF_UNIX"}, rel


def test_production_worker_runs_the_api_release_as_the_api_user_and_listens_nowhere():
    from app.jobs.runner import Worker
    import inspect
    w, api = unit("systemd/hyperchat-prod-worker.service"), unit("systemd/hyperchat-prod-api.service")
    assert w["ExecStart"] == "/opt/hyperchat-prod/current/venv/bin/python -m app.worker"
    # the same release (current), environment file, OS user and working directory as the production API
    for key in ("User", "Group", "WorkingDirectory", "EnvironmentFile"):
        assert w[key] == api[key], key
    assert w["User"] not in ("root", "hyperchat", "hyperchat-prod-stepup")
    assert w["ExecStart"].split()[0].startswith("/opt/hyperchat-prod/current/venv/")
    assert api["ExecStart"].split()[0].startswith("/opt/hyperchat-prod/current/venv/")
    # no port, no socket activation, no extra privileges
    text = _directives("systemd/hyperchat-prod-worker.service")
    for forbidden in ("--port", "--host", "ListenStream", "Sockets=", "CAP_", "User=root", "PermissionsStartOnly",
                      "stepup", "migrator", "ExecStartPre=+", "ExecStart=+", "ExecStart=!"):
        assert forbidden not in text, forbidden
    # graceful stop: running jobs get the runner's grace period before systemd kills the process
    grace = inspect.signature(Worker.__init__).parameters["shutdown_grace"].default
    assert w["KillSignal"] == "SIGTERM" and int(w["TimeoutStopSec"]) > grace
    assert (w["Restart"], w["RestartSec"]) == ("always", "3")
    assert (DEPLOY / "systemd/hyperchat-prod-worker.service").read_text().count("[Install]") == 1
    assert "WantedBy=multi-user.target" in read("systemd/hyperchat-prod-worker.service")


def test_sockets_and_workers():
    """Security audit run-5, NV5-2: each API listens only on its own systemd socket (fd 3), never on TCP."""
    prod = unit("systemd/hyperchat-prod-api.service")
    dev = unit("systemd/hyperchat-api.service")
    for u in (prod, dev):
        assert "--fd 3 --workers 2 --no-proxy-headers" in u["ExecStart"] and "--port" not in u["ExecStart"]
    assert "Requires=hyperchat-prod-api.socket" in read("systemd/hyperchat-prod-api.service")
    assert "Requires=hyperchat-api.socket" in read("systemd/hyperchat-api.service")
    assert "ListenStream=/run/hyperchat-prod-api.sock" in read("systemd/hyperchat-prod-api.socket")
    assert "ListenStream=/run/hyperchat-api.sock" in read("systemd/hyperchat-api.socket")


def test_reset_email_work_is_bounded_for_the_deployed_topology():
    """Security audit F11 follow-up: the reset-email cap is per process, so it is only a bound because the worker count
    is fixed here. Raising --workers or the cap must be a reviewed change (this test fails), and each send's deadline
    must end before systemd kills the process on a restart."""
    from app.auth import service

    for rel in ("systemd/hyperchat-api.service", "systemd/hyperchat-prod-api.service"):
        u = unit(rel)
        workers = int(re.search(r"--workers (\d+)", u["ExecStart"]).group(1))
        assert workers * service.RESET_EMAIL_SLOTS <= 8, rel  # at most 8 reset emails in flight per environment
        assert service.RESET_EMAIL_DEADLINE_SECONDS < int(u["TimeoutStopSec"]), rel


def _same_but_for_the_environment(name: str) -> tuple[str, str]:
    """The production file with production's names turned into DEV's, and the DEV file; both without comments."""
    prod, dev = _directives(f"systemd/hyperchat-prod-{name}"), _directives(f"systemd/hyperchat-{name}")
    prod, dev = (re.sub(r"(?m)^Description=.*$", "", x) for x in (prod, dev))
    return prod.replace("hyperchat-prod", "hyperchat"), dev


@pytest.mark.parametrize("name", ["settlement-sync.service", "settlement-sync.timer", "frontend.slice"])
def test_the_production_settlement_sync_and_website_slice_equal_devs(name):
    prod, dev = _same_but_for_the_environment(name)
    assert prod == dev
    assert "hyperchat-prod" not in _directives(f"systemd/hyperchat-{name}")


@pytest.mark.parametrize("app,port", [("web", 3000), ("admin", 3001), ("agency", 3003)])
def test_the_production_website_units_differ_from_dev_only_in_names_port_and_hidden_paths(app, port):
    prod, dev = _same_but_for_the_environment(f"{app}.service")
    cut = lambda x: re.sub(r"InaccessiblePaths=(.*\\\n)*.*\n", "", x)  # noqa: E731  (tested in test_deploy_isolation.py)
    assert cut(prod).replace(f"PORT={port + 100} ", f"PORT={port} ") == cut(dev) != dev


def test_cleanup_timer_is_separate():
    prod, dev = read("systemd/hyperchat-prod-cleanup.timer"), read("systemd/hyperchat-cleanup.timer")
    assert "OnCalendar=*-*-* 03:45:00 UTC" in prod and "OnCalendar=*-*-* 03:15:00 UTC" in dev
    assert "hyperchat-prod-cleanup" not in dev
    assert unit("systemd/hyperchat-prod-cleanup.service")["ExecStart"] == \
        "/opt/hyperchat-prod/current/venv/bin/python -m app.cli cleanup"


def _directives(rel: str) -> str:
    """The file without comment lines (comments may name the other environment on purpose)."""
    return "\n".join(line for line in read(rel).splitlines() if not line.lstrip().startswith("#"))


def test_production_and_dev_paths_never_cross():
    for rel in PROD_FILES:
        text = _directives(rel)
        assert "/opt/hyperchat/" not in text and "/etc/hyperchat/" not in text, rel
        assert "quicktestspace" not in text and "/run/hyperchat-api.sock" not in text and "hyperchat_dev" not in text, rel
        assert "zone=hyperchat_public:" not in text and "zone=hyperchat_public " not in text, rel
    for rel in DEV_FILES:
        text = _directives(rel)
        assert "hyperchat-prod" not in text and "api.hyperchat.space" not in text, rel
        assert "hyperchat-prod-api.sock" not in text and "hyperchat_public_prod" not in text, rel


# ── nginx ───────────────────────────────────────────────────────────────────────

def _proxy_targets(text: str) -> set[str]:
    return set(re.findall(r"proxy_pass\s+([^;]+);", text))


def test_production_site():
    site = read("nginx/api.hyperchat.space.conf")
    assert set(re.findall(r"server_name\s+([^;]+);", site)) == {"api.hyperchat.space"}
    assert _proxy_targets(site) == {"http://unix:/run/hyperchat-prod-api.sock:"}
    assert "listen 80;" in site and "listen 443 ssl;" in site and "http2 on;" in site
    assert "location ^~ /.well-known/acme-challenge/ { root /var/www/acme;" in site
    assert "return 301 https://$host$request_uri;" in site
    assert "/etc/letsencrypt/live/api.hyperchat.space/fullchain.pem" in site
    assert "/etc/letsencrypt/live/api.hyperchat.space/privkey.pem" in site
    assert "location = /nginx-health" in site
    assert "include /etc/nginx/snippets/hyperchat-prod-public-limit-zone.conf;" in site
    block = site.split("location ~ ^/api/v1/(public|metrics)/ {", 1)[1].split("}", 1)[0]
    assert "include /etc/nginx/snippets/hyperchat-prod-public-limit.conf;" in block
    assert "hyperchat-public-limit" not in site.replace("hyperchat-prod-public-limit", "")  # never the DEV zone
    assert "default_server" not in site  # the catch-all keeps handling unknown names / bare IP


def test_production_site_mirrors_dev_headers_body_size_and_timeouts():
    prod, dev = read("nginx/api.hyperchat.space.conf"), read("nginx/api.quicktestspace.site.conf")
    for pattern in (r"add_header [^;]+;", r"client_max_body_size [^;]+;", r"proxy_(?:connect|read)_timeout [^;]+;",
                    r"proxy_set_header [^;]+;", r"ssl_(?:protocols|session_cache|session_timeout|session_tickets) [^;]+;",
                    r"return 429 [^;]+;"):
        assert [v.replace("$hyperchat_prod_", "$hyperchat_") for v in re.findall(pattern, prod)] \
            == re.findall(pattern, dev), pattern


def test_bootstrap_site_needs_no_certificate():
    directives = _directives("nginx/api.hyperchat.space.acme.conf")
    assert "listen 80;" in directives and "443" not in directives and "ssl" not in directives
    assert "server_name api.hyperchat.space;" in directives and "/.well-known/acme-challenge/" in directives
    assert "proxy_pass" not in directives


def test_production_rate_limit_zone_is_separate_with_the_same_behaviour():
    pz, pl = read("nginx/snippets/hyperchat-prod-public-limit-zone.conf"), read("nginx/snippets/hyperchat-prod-public-limit.conf")
    dz, dl = read("nginx/snippets/hyperchat-public-limit-zone.conf"), read("nginx/snippets/hyperchat-public-limit.conf")
    assert "zone=hyperchat_public_prod:10m rate=10r/s;" in pz and "zone=hyperchat_public:10m rate=10r/s;" in dz
    assert "limit_req zone=hyperchat_public_prod burst=20 nodelay;" in pl
    assert "limit_req zone=hyperchat_public burst=20 nodelay;" in dl
    for line in ("limit_req_status 429;", "error_page 429 = @hyperchat_rate_limited;"):
        assert line in pl and line in dl


@pytest.mark.parametrize("site_rel,prefix,zone", [
    ("nginx/api.quicktestspace.site.conf", "hyperchat-", "hyperchat_webhook"),
    ("nginx/api.hyperchat.space.conf", "hyperchat-prod-", "hyperchat_webhook_prod"),
])
def test_every_webhook_route_is_rate_limited(site_rel, prefix, zone):
    """T22 (behaviour: tests/e2e/nginx_ratelimit_check.sh): one ^~ location covers /api/v1/webhooks/, every webhook
    route the app serves lives under it, and each site uses its own zone."""
    from app.main import create_app

    site = read(site_rel)
    assert f"include /etc/nginx/snippets/{prefix}webhook-limit-zone.conf;" in site
    block = site.split("location ^~ /api/v1/webhooks/ {", 1)[1].split("}", 1)[0]
    assert f"include /etc/nginx/snippets/{prefix}webhook-limit.conf;" in block
    assert _proxy_targets(block) == _proxy_targets(site) and "X-Forwarded-For" in block
    other = "hyperchat-prod-" if prefix == "hyperchat-" else "hyperchat-"
    assert f"{other}webhook-limit" not in site.replace(f"{prefix}webhook-limit", "")  # never the other site's zone
    zone_file, limit = read(f"nginx/snippets/{prefix}webhook-limit-zone.conf"), read(f"nginx/snippets/{prefix}webhook-limit.conf")
    client = "$hyperchat_prod_client" if prefix == "hyperchat-prod-" else "$hyperchat_client"
    assert f"limit_req_zone {client} zone={zone}:10m rate=10r/s;" in zone_file
    assert f"limit_req zone={zone} burst=50 nodelay;" in limit
    assert "limit_req_status 429;" in limit and "error_page 429 = @hyperchat_rate_limited;" in limit
    paths = {p for p in create_app().openapi()["paths"] if "webhook" in p}
    assert paths == {f"/api/v1/webhooks/{w}" for w in ("razorpay", "stripe", "didit", "telegram", "discord")}


@pytest.mark.anyio
@pytest.mark.parametrize("site_rel,prefix,domain,agency", [
    ("nginx/api.quicktestspace.site.conf", "hyperchat-", "quicktestspace.site", ["https://partners.quicktestspace.site"]),
    ("nginx/api.hyperchat.space.conf", "hyperchat-prod-", "hyperchat.space", ["https://partners.hyperchat.space"]),
])
async def test_nginx_own_429_allows_exactly_the_origins_the_api_allows(site_rel, prefix, domain, agency):
    """P-12 (behaviour: tests/e2e/nginx_ratelimit_check.sh): the maps in the zone file against the API's own CORS."""
    from app.security.cors import CorsMiddleware

    zone = read(f"nginx/snippets/{prefix}app-limit-zone.conf")
    site = read(site_rel)
    assert f"    location / {{\n        include /etc/nginx/snippets/{prefix}app-limit.conf;" in site
    assert "limit" not in site.split("location ^~ /obs/ {", 1)[1].split("}", 1)[0]

    def rows(name):
        body = re.search(rf'map "[^"]+" \${name} {{(.+?)\n}}', zone, re.S).group(1)
        return dict(re.findall(r'"([^"]+)" (\S+);', body.replace('default "";', "")))
    var = prefix.replace("-", "_")
    origin_of, cookies_of = rows(f"{var}origin"), rows(f"{var}origin_cookies")
    session = {f"https://{h}.{domain}" for h in ("auth", "dashboard")}
    admin, public = {f"https://admin.{domain}"}, {f"https://{domain}", f"https://overlay.{domain}", f"https://auth.{domain}"}

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 429, "headers": []})

    api = CorsMiddleware(app, allowed_origins=frozenset(session | admin), admin_origins=frozenset(admin),
                         public_origins=frozenset(public), agency_origins=frozenset(agency))
    known = session | admin | public | set(agency)
    near = {f"http://{domain}", f"https://{domain}.example", f"https://{domain}:8443", "https://evil.invalid", "null", ""}
    for area, path in (("site", "/api/v1/dashboard/stats"), ("admin", "/api/v1/admin/users"), ("admin", "/api/v1/auth/mfa"),
                       ("agency", "/api/v1/agency/session"), ("site", "/api/v1/administrators")):
        pattern = [(re.compile(p), a) for p, a in re.findall(r'"~(\^/api[^"]+)" (\w+);', zone)]
        assert next((a for p, a in pattern if p.search(path)), "site") == area
        for origin in known | near:
            sent = []

            async def send(message):
                sent.append({k.decode(): v.decode() for k, v in message["headers"]})
            await api({"type": "http", "method": "GET", "path": path, "headers": [(b"origin", origin.encode())]}, None, send)
            allowed = sent[0].get("access-control-allow-origin")
            assert origin_of.get(f"{area} {origin}") == allowed, (path, origin)
            assert (f"{area} {origin}" in cookies_of) == bool(allowed and "access-control-allow-credentials" in sent[0])


def test_dev_site_unchanged_in_meaning():
    dev = read("nginx/api.quicktestspace.site.conf")
    assert set(re.findall(r"server_name\s+([^;]+);", dev)) == {"api.quicktestspace.site"}
    assert _proxy_targets(dev) == {"http://unix:/run/hyperchat-api.sock:"}


def test_dev_site_enables_http2_in_a_form_nginx_1_24_accepts():
    # DEV's own host runs Ubuntu 24.04's nginx 1.24, which has no "http2" directive; production keeps "http2 on;"
    dev = [line.split("#", 1)[0].strip() for line in read("nginx/api.quicktestspace.site.conf").splitlines()]
    assert "listen 443 ssl http2;" in dev and "http2 on;" not in dev


# ── PostgreSQL ident maps ───────────────────────────────────────────────────────

def _map(rel: str) -> set[tuple[str, ...]]:
    return {tuple(line.split()) for line in read(rel).splitlines() if line.strip() and not line.startswith("#")}


def test_production_ident_map_excludes_the_dev_user():
    prod = _map("postgres/pg_ident.production.conf")
    assert prod == {("hyperchat", "root", "hyperchat_migrator"), ("hyperchat", "root", "hyperchat_app"),
                    ("hyperchat", "root", "hyperchat_worker"), ("hyperchat", "root", "hyperchat_readonly"),
                    ("hyperchat", "hyperchat-prod", "hyperchat_app"), ("hyperchat", "hyperchat-prod", "hyperchat_worker"),
                    ("hyperchat", "hyperchat-prod", "hyperchat_lifecycle"),  # KYC PR4: creator status transitions
                    ("hyperchat", "root", "hyperchat_auth"), ("hyperchat", "hyperchat-prod", "hyperchat_auth"),  # 0024
                    ("hyperchat", "hyperchat-prod-stepup", "hyperchat_stepup"),  # 0025: the verifier's own user
                    ("hyperchat", "root", "hyperchat_payrecovery"),  # 0053: recovery, root only
                    ("hyperchat", "hyperchat-prod-alerts", "hyperchat_alertdelivery"),  # 0054: their own users
                    ("hyperchat", "hyperchat-prod-paymonitor", "hyperchat_paymonitor"),
                    ("hyperchat", "hyperchat-prod-stripemon", "hyperchat_paymonitor"),  # 0088 (W8)
                    ("hyperchat", "hyperchat-prod-rates", "hyperchat_rates"),  # 0065 (F-1): its own user
                    ("hyperchat", "hyperchat-prod-invscan", "hyperchat_invoice_scan"),  # migration 0077 (D2)
                    ("hyperchat", "hyperchat-prod-ledger", "hyperchat_ledger_poster"),  # 0087
                    ("hyperchat", "hyperchat-prod-settle", "hyperchat_settle")}  # migration 0099 (A5): its own user
    assert not any(system == "hyperchat" for _, system, _ in prod)
    dev = _map("postgres/pg_ident.conf")  # DEV cluster template: unchanged, no production user
    assert ("hyperchat", "hyperchat", "hyperchat_app") in dev and not any("hyperchat-prod" in e for e in dev)


# ── environment template ────────────────────────────────────────────────────────

def _env(rel: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in read(rel).splitlines() if line and not line.startswith("#"))


def test_production_env_template_values():
    env = _env("api.env.production.example")
    assert env == {
        "HYPERCHAT_APP_ENV": "production", "HYPERCHAT_LOG_LEVEL": "INFO", "HYPERCHAT_ENABLE_DOCS": "false",
        "HYPERCHAT_DB_ENABLED": "true", "HYPERCHAT_DB_HOST": "/var/run/postgresql", "HYPERCHAT_DB_PORT": "5432",
        "HYPERCHAT_DB_NAME": "hyperchat", "HYPERCHAT_DB_USER": "hyperchat_app",
        "HYPERCHAT_DB_LIFECYCLE_USER": "hyperchat_lifecycle", "HYPERCHAT_DB_AUTH_USER": "hyperchat_auth",
        "HYPERCHAT_DB_LABEL": "PROD hyperchat (HyperChat v2 production)", "HYPERCHAT_DB_POOL_MIN": "1",
        "HYPERCHAT_DB_POOL_MAX": "4", "HYPERCHAT_FRONTEND_URL": "https://hyperchat.space",
        "HYPERCHAT_ALLOWED_ORIGINS": "", "HYPERCHAT_SESSION_COOKIE_SAMESITE": "lax", "HYPERCHAT_SESSION_IDLE_DAYS": "7",
        "HYPERCHAT_SESSION_ABSOLUTE_DAYS": "30", "HYPERCHAT_ADMIN_SESSION_IDLE_HOURS": "2",
        "HYPERCHAT_ADMIN_SESSION_ABSOLUTE_HOURS": "12", "HYPERCHAT_AUTH_RETURN_INVITE_LINKS": "false",
        "HYPERCHAT_EMAIL_BACKEND": "disabled", "HYPERCHAT_EMAIL_ACTIVE_CATEGORIES": "",
        "HYPERCHAT_EMAIL_RECIPIENT_ALLOWLIST": "",
        "HYPERCHAT_EMAIL_FROM": "HyperChat <no-reply@hyperchat.space>",
        # the worker (hyperchat-prod-worker.service): every integration explicitly off until approved
        "HYPERCHAT_WORKER_CONCURRENCY": "2", "HYPERCHAT_AUDIO_PROVIDERS_ENABLED": "false",
        "HYPERCHAT_REALTIME_ENABLED": "false", "HYPERCHAT_BOTS_ENABLED": "false",
        # media deletion stays held until the gates in deploy/README.md pass
        "HYPERCHAT_MEDIA_CLEANUP_HOLD": "true"}


def test_production_env_template_passes_the_production_guards(monkeypatch):
    for key in list(__import__("os").environ):
        if key.startswith("HYPERCHAT_"):
            monkeypatch.delenv(key)
    s = Settings(_env_file=str(DEPLOY / "api.env.production.example"))
    assert s.app_env == "production" and s.db_name == "hyperchat" and s.db_port == 5432
    assert s.session_cookie_samesite == "lax" and s.browser_origins == frozenset({"https://hyperchat.space"})
    assert s.auth_secret is None and s.google_enabled is False and s.resend_api_key is None
    assert s.email_categories == ()  # no email category in production until its domains are approved
    # the worker's integrations: all off, nothing configured, until set on the server with approval
    assert s.worker_concurrency == 2 and s.audio_providers_enabled is False and s.realtime_enabled is False
    assert s.bots_enabled is False and not s.telegram_configured and not s.discord_configured
    assert s.media_cleanup_hold is True and s.soundboard_cleanup_delete_bucket == ""
    assert s.audio_provider_names() == [] and not s.pusher_groups_configured
    assert s.r2_public_base is None and s.tts_moderation_hash_key is None
    assert s.db_user == "hyperchat_app"  # the worker's role: the API's DML-only role, never migrator / owner / stepup


def test_every_worker_setting_in_the_production_template_is_a_real_setting():
    """No invented keys: every HYPERCHAT_ key named in the template, set or commented, is a Settings field."""
    fields = {name.upper() for name in Settings.model_fields}
    named = set(re.findall(r"(?m)^#?\s*HYPERCHAT_([A-Z0-9_]+)=", read("api.env.production.example")))
    assert named and named <= fields, sorted(named - fields)
    for key in ("WORKER_CONCURRENCY", "AUDIO_PROVIDERS_ENABLED", "MINIMAX_API_KEY", "ELEVENLABS_API_KEY",
                "SARVAM_API_KEY", "TTS_MODERATION_HASH_KEY", "REALTIME_ENABLED", "PUSHER_APP_ID_1", "PUSHER_KEY_1",
                "PUSHER_SECRET_1", "PUSHER_CLUSTER_1", "REALTIME_PUBLISH_RATE", "R2_ACCOUNT_ID", "R2_BUCKET",
                "R2_PUBLIC_BASE_URL", "BOTS_ENABLED", "TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET",
                "DISCORD_BOT_TOKEN", "DISCORD_PUBLIC_KEY", "DISCORD_APPLICATION_ID"):
        assert key in named, key
    # the allow-lists are DEV-only (ignored in production): not offered in the production template
    assert not {"BOT_RECIPIENT_ALLOWLIST", "BOT_CREATOR_ALLOWLIST"} & named


SECRET_KEYS = ("SECRET", "PASSWORD", "API_KEY", "CLIENT_ID", "TOKEN")


@pytest.mark.parametrize("rel", ["api.env.production.example", "api.env.example"])
def test_templates_hold_no_secrets(rel):
    for key, value in _env(rel).items():
        if any(word in key for word in SECRET_KEYS):
            assert value == "", key
    assert not re.search(r"(?m)^HYPERCHAT_[A-Z_]*(SECRET|PASSWORD|API_KEY)=\S", read(rel))
    assert "localhost" not in "".join(v for k, v in _env("api.env.production.example").items())


def test_no_supabase_in_deployment_files():
    for path in DEPLOY.rglob("*"):
        if path.is_file():
            assert "supabase" not in path.read_text(errors="ignore").lower(), path
    for req in ("backend/requirements.txt", "backend/requirements-dev.txt", "database/requirements.txt"):
        assert "supabase" not in (REPO / req).read_text().lower(), req


# ── DEV website on Oracle: nginx (behaviour: tests/e2e/nginx_ratelimit_check.sh) ─────────────────────────────────────

FRONTEND_SITES = ["nginx/quicktestspace.site.conf", "nginx/admin.quicktestspace.site.conf",
                  "nginx/partners.quicktestspace.site.conf"]
FRONTEND_FILES = FRONTEND_SITES + ["nginx/hyperchat-site-internal.conf", "nginx/conf.d/hyperchat-frontend.conf",
                                   "nginx/snippets/hyperchat-frontend-limit.conf",
                                   "nginx/snippets/hyperchat-frontend-proxy.conf",
                                   "nginx/snippets/hyperchat-frontend-server.conf"]
# Every DEV website host; app.quicktestspace.site is in the web app's built-in map but has no DNS and no vhost.
DEV_WEBSITE_HOSTS = {"quicktestspace.site", "www.quicktestspace.site", "auth.quicktestspace.site",
                     "dashboard.quicktestspace.site", "overlay.quicktestspace.site", "admin.quicktestspace.site",
                     "partners.quicktestspace.site"}
NGINX_OWNED = ("Strict-Transport-Security", "X-Content-Type-Options", "X-Robots-Tag")


def servers(rel: str) -> list[str]:
    """The top-level server { } blocks of a site file (braces balanced)."""
    text, out, depth, start = read(rel), [], 0, None
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0 and re.search(r"server\s*$", text[:i]):
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start is not None:
                out.append(text[start:i + 1])
                start = None
    return out


def names(block: str) -> set[str]:
    return set(re.search(r"server_name ([^;]+);", block).group(1).split())


def tls_servers() -> list[str]:
    return [b for rel in FRONTEND_SITES for b in servers(rel) if "listen 443" in b]


def test_dev_website_hosts_match_the_apps_host_maps_and_the_runbook():
    in_nginx = set().union(*(names(b) for rel in FRONTEND_SITES for b in servers(rel)))
    assert in_nginx == DEV_WEBSITE_HOSTS
    hosts_ts = (REPO / "frontend/apps/web/lib/hosts.ts").read_text()
    web_map = set(re.findall(r'"([a-z.]+\.quicktestspace\.site|quicktestspace\.site)=\w+"', hosts_ts))
    assert web_map == {"quicktestspace.site", "app.quicktestspace.site", "auth.quicktestspace.site",
                       "dashboard.quicktestspace.site", "overlay.quicktestspace.site"}
    assert '["www.quicktestspace.site", "quicktestspace.site"]' in hosts_ts  # the www redirect
    admin = (REPO / "frontend/apps/admin/lib/policy.ts").read_text()
    assert "admin.quicktestspace.site" in re.search(r'DEFAULT_ADMIN_HOSTS = "([^"]+)"', admin).group(1).split(",")
    assert web_map - {"app.quicktestspace.site"} | {"www.quicktestspace.site", "admin.quicktestspace.site",
                                                    "partners.quicktestspace.site"} == DEV_WEBSITE_HOSTS
    runbook = (DEPLOY / "README.md").read_text().split("## DEV website on Oracle", 1)[1].split("\n## ", 1)[0]
    table = set(re.findall(r"^\| `([a-z.]*quicktestspace\.site)` \|", runbook, re.M))
    assert table == DEV_WEBSITE_HOSTS | {"api.quicktestspace.site"}


def test_only_the_overlay_and_api_hosts_skip_the_dev_password():
    protected, open_ = set(), set()
    for block in tls_servers():
        if "proxy_pass" not in block:
            assert re.search(r"location / \{ return 308 https://quicktestspace\.site\$request_uri; \}", block)
            continue  # www: a redirect only, before any password
        (protected if 'auth_basic "HyperChat DEV";' in block else open_).update(names(block))
    assert open_ == {"overlay.quicktestspace.site"}
    assert protected == DEV_WEBSITE_HOSTS - {"www.quicktestspace.site", "overlay.quicktestspace.site"}
    assert "auth_basic" not in read("nginx/api.quicktestspace.site.conf")  # webhooks, Google callback, OBS API
    for rel in FRONTEND_SITES:  # Let's Encrypt HTTP-01 stays open on every port-80 server
        for block in servers(rel):
            if "listen 80;" in block:
                assert "location ^~ /.well-known/acme-challenge/ { root /var/www/acme;" in block
                assert "auth_basic" not in block


def test_each_header_has_one_setter_and_the_password_never_reaches_an_app():
    proxy = read("nginx/snippets/hyperchat-frontend-proxy.conf")
    server = read("nginx/snippets/hyperchat-frontend-server.conf")
    assert 'proxy_set_header Authorization "";' in proxy
    for header in NGINX_OWNED:
        assert f"proxy_hide_header {header};" in proxy
        setters = [rel for rel in FRONTEND_FILES if re.search(rf"add_header {header}\b", read(rel))]
        assert setters == ["nginx/snippets/hyperchat-frontend-server.conf"], (header, setters)
    assert re.search(r'add_header X-Robots-Tag "noindex, nofollow" always;', server)
    for rel in FRONTEND_FILES:  # the apps own CSP, framing and referrer policy; nginx never sets them
        text = read(rel)
        for header in ("Content-Security-Policy", "X-Frame-Options", "Referrer-Policy"):
            assert f"add_header {header}" not in text, (rel, header)
    internal = read("nginx/hyperchat-site-internal.conf")
    assert re.findall(r"add_header (\S+)", internal) == ["Cache-Control"]  # the marketing site's immutable /assets/
    # nginx's own 429 is never stored, on the website and on both API sites (behaviour: tests/e2e/nginx_ratelimit_check.sh)
    assert 'map $status $hyperchat_frontend_cache { default ""; 429 no-store; }' in read("nginx/conf.d/hyperchat-frontend.conf")
    assert "add_header Cache-Control $hyperchat_frontend_cache always;" in server
    for site in ("api.quicktestspace.site", "api.hyperchat.space"):
        own = read(f"nginx/{site}.conf").split("location @hyperchat_rate_limited {", 1)[1].split("}", 1)[0]
        assert "add_header Cache-Control no-store always;" in own
    for block in tls_servers():
        if "proxy_pass" in block:
            assert "include /etc/nginx/snippets/hyperchat-frontend-proxy.conf;" in block
            assert "include /etc/nginx/snippets/hyperchat-frontend-limit.conf;" in block
            assert re.search(r"proxy_pass http://127\.0\.0\.1:300[013];", block)
        assert "include /etc/nginx/snippets/hyperchat-frontend-server.conf;" in block
        assert "add_header" not in block  # a location- or server-level add_header would drop the snippet's ones


def test_dev_website_logs_carry_no_query_string_and_refresh_is_never_public():
    zone = read("nginx/conf.d/hyperchat-frontend.conf")
    fmt = re.search(r"log_format hyperchat_frontend_noquery (.+?);", zone, re.S).group(1)
    assert "$uri" in fmt and "$request_uri" not in fmt and "$args" not in fmt and "$http_referer" not in fmt
    assert "$request " not in fmt and "$query_string" not in fmt
    for rel in FRONTEND_SITES:
        for line in re.findall(r"access_log [^;]+;", read(rel)):
            assert line.endswith("hyperchat_frontend_noquery;"), (rel, line)
    assert re.search(r"access_log \S+ hyperchat_frontend_noquery;", read("nginx/snippets/hyperchat-frontend-server.conf"))
    for block in tls_servers():
        if "proxy_pass http://127.0.0.1:3000;" in block:  # the web app: its refresh route is loopback-only
            assert "location ~* ^/api/revalidate(/|$) { return 404; }" in block


def test_the_dev_api_exempts_only_the_real_local_peer_and_production_nothing():
    dev = read("nginx/snippets/hyperchat-public-limit-zone.conf")
    rules = [line for line in dev.splitlines() if line and not line.startswith("#")]
    assert rules == [
        'map $binary_remote_addr $hyperchat_client { default $binary_remote_addr; '
        '"~(?s)^(?<hyperchat_block>.{8}).{8}\\z" $hyperchat_block; }',
        "geo $realip_remote_addr $hyperchat_public_local { default 0; 127.0.0.1/32 1; }",
        'map $hyperchat_public_local $hyperchat_public_key { 1 ""; default $hyperchat_client; }',
        "limit_req_zone $hyperchat_public_key zone=hyperchat_public:10m rate=10r/s;"]
    assert "geo" not in read("nginx/snippets/hyperchat-prod-public-limit-zone.conf")
    assert "real_ip" not in read("nginx/api.quicktestspace.site.conf")  # nothing rewrites the peer address today


def test_every_dev_website_file_is_in_the_ci_nginx_check():
    harness = (REPO / "tests/e2e/nginx_ratelimit_check.sh").read_text()
    listed = re.search(r'FRONTEND_SITES="([^"]+)"', harness).group(1).split()
    on_disk = {p.name for p in (DEPLOY / "nginx").glob("*.conf")} - {"00-catchall.conf", "api.quicktestspace.site.conf",
                                                                    "api.hyperchat.space.conf",
                                                                    "api.hyperchat.space.acme.conf"}
    assert set(listed) == on_disk
    assert re.search(r'CONFD="\$ROOT/deploy/nginx/conf.d/hyperchat-frontend.conf"', harness)
    for rel in FRONTEND_SITES:  # the http-context file is never included by a site (conf.d loads it first)
        assert "hyperchat-frontend.conf" not in read(rel)
