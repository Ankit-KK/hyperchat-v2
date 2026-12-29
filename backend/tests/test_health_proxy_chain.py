"""Security audit F5 and run-5 NV5-2: the public /health hides release, environment and database label from anyone
who is not on the server itself, and no OS user on the VPS but nginx (and root) can choose the client address the
rate limits and audit records see. That rests on the transport, not on the route:
  * each API listens only on a systemd-owned Unix socket, root:www-data 0660 (deploy/systemd/*-api.socket), handed
    to uvicorn as fd 3; nothing listens on TCP, so 127.0.0.1 (shared by every local user) is no longer a way in;
  * Nginx proxies to unix: and appends the TCP peer it saw itself as the last hop ($realip_remote_addr);
  * app.core.proxy takes the right-most X-Forwarded-For hop only from a Unix-socket peer (no address); a TCP peer's
    headers are never read, and a socket peer without the header is a local deploy check.
These tests exercise that boundary at three levels; see docs/backend-security-audit.md (F5) for what each proves.

1. The checked-in systemd units, sockets and Nginx sites still have exactly the settings the other tests assume.
2. The real app, reached as nginx reaches it (a Unix-socket peer: scope client None) and from TCP peers, with
   attacker-supplied X-Forwarded-For values.
3. A real Nginx (the production site's own forwarding directives) in front of a real Uvicorn process on a Unix
   socket with the production unit's flags, requested from a non-loopback address. Needs nginx; skipped otherwise.
"""

import asyncio
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.proxy import CLOUDFLARE_RANGES, LOCAL, UnixSocketProxyHeaders, forwarded_client

ROOT = Path(__file__).resolve().parents[2]
UNITS = [ROOT / "deploy/systemd/hyperchat-api.service", ROOT / "deploy/systemd/hyperchat-prod-api.service"]
SOCKETS = {UNITS[0]: (ROOT / "deploy/systemd/hyperchat-api.socket", "/run/hyperchat-api.sock"),
           UNITS[1]: (ROOT / "deploy/systemd/hyperchat-prod-api.socket", "/run/hyperchat-prod-api.sock")}
SITES = {ROOT / "deploy/nginx/api.quicktestspace.site.conf": "/run/hyperchat-api.sock",
         ROOT / "deploy/nginx/api.hyperchat.space.conf": "/run/hyperchat-prod-api.sock"}
PROD_SITE = ROOT / "deploy/nginx/api.hyperchat.space.conf"
PUBLIC_BODY = {"status": "ok", "database": {"status": "disabled"}}
SECRET_FIELDS = ("release", "environment", "label", "service", "hyperchat-api")


def exec_start(unit: Path) -> str:
    text = unit.read_text(encoding="utf-8").replace("\\\n", " ")
    return re.search(r"^ExecStart=(.+)$", text, re.M).group(1)


def directives(path: Path) -> dict[str, str]:
    return dict(re.findall(r"^(\w+)=(.*)$", path.read_text(encoding="utf-8"), re.M))


def proxy_headers(site: Path) -> list[str]:
    """The proxy_set_header lines of the site's catch-all `location / {` block (the one /health goes through)."""
    block = site.read_text(encoding="utf-8").rsplit("location / {", 1)[1].split("}", 1)[0]
    return [line.strip() for line in block.splitlines() if line.strip().startswith("proxy_set_header")]


# ── 1. configuration the tests below rely on ────────────────────────────────────

@pytest.mark.parametrize("unit", UNITS, ids=lambda p: p.name)
def test_the_api_listens_only_on_its_systemd_socket(unit):
    cmd = exec_start(unit)
    assert "--fd 3" in cmd and "--no-proxy-headers" in cmd  # app.core.proxy decides the address, not uvicorn
    for tcp in ("--host", "--port", "--uds", "--forwarded-allow-ips", "127.0.0.1", "0.0.0.0"):
        assert tcp not in cmd, tcp
    sock, path = SOCKETS[unit]
    service = directives(unit)
    assert service["Requires"] == sock.name and sock.name in service["After"]
    s = directives(sock)
    assert (s["ListenStream"], s["SocketUser"], s["SocketGroup"], s["SocketMode"], s["Accept"]) == (
        path, "root", "www-data", "0660", "no")  # only nginx's group and root can connect


XFF = 'proxy_set_header X-Forwarded-For "$proxy_add_x_forwarded_for, $realip_remote_addr";'


def location_blocks(text: str) -> list[tuple[str, str]]:
    """(header, body) of every `location ... {` block, nested ones included, by brace matching (comments dropped)."""
    text = re.sub(r"#[^\n]*", "", text)
    out = []
    for m in re.finditer(r"\blocation\b([^{;]*)\{", text):
        depth, i = 1, m.end()
        while depth and i < len(text):
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        out.append((m.group(1).strip(), text[m.end():i - 1]))
    return out


def unsafe_socket_locations(text: str) -> list[str]:
    """Locations that proxy to a Unix socket but would forward a request without nginx's X-Forwarded-For.

    app.core.proxy treats a socket peer without the header as a local deploy check (LOCAL, /health details), so every
    such location must set it itself: nginx inherits proxy_set_header from an outer level only when the location sets
    none, so an inherited header is one later edit away from silently disappearing. Exactly one, never overridden."""
    bad = []
    for header, body in location_blocks(text):
        own = body  # this block's own directives: every nested location removed, wherever it sits
        for _, nested in location_blocks(body):
            own = own.replace(nested, "")
        if "proxy_pass http://unix:" not in own:
            continue
        lines = [line.strip() for line in own.splitlines()]
        xff = [line for line in lines if re.match(r"proxy_set_header\s+X-Forwarded-For\b", line, re.I)]
        if xff != [XFF] or any(re.match(r"proxy_pass_request_headers\s+off", line) for line in lines):
            bad.append(header)
    return bad


@pytest.mark.parametrize("conf", sorted((ROOT / "deploy/nginx").rglob("*.conf")), ids=lambda p: p.name)
def test_every_location_that_proxies_to_the_socket_sets_x_forwarded_for_itself(conf):
    """A location proxying to the socket without the header would make every public request LOCAL (NV5-2 review)."""
    text = conf.read_text(encoding="utf-8")
    assert unsafe_socket_locations(text) == []
    if conf.parent.name == "snippets" and conf.name != FRONTEND_PROXY.name:  # neither proxy nor replace headers
        assert "proxy_pass" not in text and "proxy_set_header" not in text


# The DEV website's proxy settings (deploy/README.md "DEV website on Oracle") are the one snippet that sets headers.
# It is safe only while it proxies to nothing itself and no location that reaches an API socket ever includes it.
FRONTEND_PROXY = ROOT / "deploy/nginx/snippets/hyperchat-frontend-proxy.conf"
FRONTEND_INCLUDE = "include /etc/nginx/snippets/hyperchat-frontend-proxy.conf;"


def socket_locations_including_the_frontend_proxy(text: str) -> list[str]:
    return [h for h, body in location_blocks(text) if "proxy_pass http://unix:" in body and FRONTEND_INCLUDE in body]


def test_the_frontend_proxy_snippet_never_reaches_an_api_socket():
    assert "proxy_pass" not in FRONTEND_PROXY.read_text(encoding="utf-8")
    for conf in sorted((ROOT / "deploy/nginx").rglob("*.conf")):
        text = conf.read_text(encoding="utf-8")
        assert socket_locations_including_the_frontend_proxy(text) == [], conf.name
        if conf in SITES or conf.name.startswith("api."):  # no API or production vhost includes it at all
            assert FRONTEND_INCLUDE not in text, conf.name
    # the check catches it: the include added to an API location is found
    for site in SITES:
        text = site.read_text(encoding="utf-8")
        added = text.replace(XFF, XFF + "\n        " + FRONTEND_INCLUDE, 1)
        assert socket_locations_including_the_frontend_proxy(added) != []


def test_the_location_check_catches_a_missing_or_overridden_header():
    site = PROD_SITE.read_text(encoding="utf-8")
    proxied = [h for h, body in location_blocks(site) if "proxy_pass http://unix:" in body]
    assert len(proxied) == 5  # public|metrics, obs|realtime, webhooks (T22), obs pages (P-12), / : every one is checked
    assert unsafe_socket_locations(site.replace(XFF, "", 1)) == [proxied[0]]
    assert unsafe_socket_locations(site.replace(XFF, XFF + "\n        proxy_set_header X-Forwarded-For 127.0.0.1;", 1))
    assert unsafe_socket_locations(site.replace(XFF, "# " + XFF, 1)) == [proxied[0]]  # a comment is not a directive
    nested = "server {\n    location /a/ {\n        proxy_pass http://unix:/run/x.sock:;\n" \
             "        location /a/b/ { proxy_pass http://unix:/run/x.sock:; }\n        " + XFF + "\n    }\n}\n"
    assert unsafe_socket_locations(nested) == ["/a/b/"]  # a nested location does not inherit a header it overrides


@pytest.mark.parametrize("site", SITES, ids=lambda p: p.name)
def test_nginx_proxies_to_the_socket_and_appends_the_real_client_address(site):
    text = site.read_text(encoding="utf-8")
    assert set(re.findall(r"proxy_pass (\S+);", text)) == {f"http://unix:{SITES[site]}:"}  # never loopback TCP
    assert text.count("proxy_pass ") == text.count(XFF) >= 1
    assert "real_ip" not in text and "set_real_ip_from" not in text  # only the Cloudflare snippet below rewrites it
    assert XFF in proxy_headers(site)


CLOUDFLARE_SNIPPET = ROOT / "deploy/nginx/snippets/hyperchat-cloudflare-origin.conf"
CLOUDFLARE_INCLUDE = "include /etc/nginx/snippets/hyperchat-cloudflare-origin.conf;"


def test_the_cloudflare_snippet_locks_the_origin_and_rewrites_only_cloudflares_ranges():
    """LB-7. The lock and the rewrite are one file, so neither can be turned on without the other. Behaviour with a
    real nginx: tests/e2e/nginx_ratelimit_check.sh."""
    lines = [line for line in CLOUDFLARE_SNIPPET.read_text(encoding="utf-8").splitlines()
             if line and not line.startswith("#")]
    assert lines == [
        "ssl_client_certificate /etc/nginx/cloudflare/hyperchat-aop-ca.pem;",
        "ssl_verify_client optional;",
        "set $hyperchat_via_cloudflare $ssl_client_verify;",
        "if ($realip_remote_addr = 127.0.0.1) { set $hyperchat_via_cloudflare SUCCESS; }",
        "if ($hyperchat_via_cloudflare != SUCCESS) { return 403; }",
        "real_ip_header CF-Connecting-IP;",
        "real_ip_recursive off;",
        *(f"set_real_ip_from {net};" for net in CLOUDFLARE_RANGES)]


def test_the_cloudflare_snippet_is_included_nowhere_yet():
    """Turning it on is an owner decision: uncommenting the line must change this test in the same pull request."""
    for conf in sorted((ROOT / "deploy/nginx").rglob("*.conf")):
        text = conf.read_text(encoding="utf-8")
        assert CLOUDFLARE_INCLUDE not in re.sub(r"#[^\n]*", "", text), conf.name
        if conf in SITES:  # its one place: the TLS server block, before any location
            tls = text.split("listen 443", 1)[1]
            assert text.count("    # " + CLOUDFLARE_INCLUDE) == 1
            assert tls.index(CLOUDFLARE_INCLUDE) < tls.index("location ")
    # the website hosts: once in the snippet that every one of their TLS blocks includes (test_deploy_production.py)
    website = (ROOT / "deploy/nginx/snippets/hyperchat-frontend-server.conf").read_text(encoding="utf-8")
    assert website.count("\n# " + CLOUDFLARE_INCLUDE + "\n") == 1


# ── 2. the real app, reached through the socket (as nginx) and over TCP ─────────

@pytest.fixture
def create_app(monkeypatch):
    monkeypatch.setenv("HYPERCHAT_DB_ENABLED", "false")
    monkeypatch.setenv("HYPERCHAT_APP_ENV", "test")
    from app.core.config import get_settings

    get_settings.cache_clear()
    from app.main import create_app

    yield create_app
    get_settings.cache_clear()


def through_socket(create_app) -> TestClient:
    """A Unix-socket peer: uvicorn gives it no address (scope client None). On the VPS only nginx and root."""
    return TestClient(create_app(), client=None)


def assert_public(response):
    assert response.status_code == 200 and response.json() == PUBLIC_BODY
    for field in SECRET_FIELDS:
        assert field not in response.text


@pytest.mark.parametrize("forwarded", [
    "203.0.113.9",                     # a normal public request: Nginx sent the client's address
    "127.0.0.1, 203.0.113.9",          # the attacker sent X-Forwarded-For: 127.0.0.1; Nginx appended the real one
    "::1, 127.0.0.1, 203.0.113.9",     # several forged loopback entries
    "127.0.0.1,203.0.113.9",           # no space after the comma
    "127.0.0.1, not-an-address",       # a malformed last hop is never used: the address stays unknown
])
def test_forged_loopback_through_the_socket_stays_public(create_app, forwarded):
    with through_socket(create_app) as nginx_peer:
        assert_public(nginx_peer.get("/health", headers={"X-Forwarded-For": forwarded}))


def test_a_tcp_peer_never_chooses_its_address(create_app):
    """A TCP connection (none exists on the VPS any more; a development server, the test client): its X-Forwarded-For
    is never read, so it cannot pick a rate-limit key or an audit address."""
    with TestClient(create_app(), client=("198.51.100.7", 40000)) as outsider:
        assert_public(outsider.get("/health", headers={"X-Forwarded-For": "127.0.0.1"}))
        assert_public(outsider.get("/health"))
    with TestClient(create_app(), client=("127.0.0.1", 40000)) as loopback:  # its own address counts, not the header
        assert loopback.get("/health", headers={"X-Forwarded-For": "203.0.113.5"}).json()["service"] == "hyperchat-api"


def test_genuine_local_health_check_keeps_the_deploy_details(create_app):
    """curl --unix-socket /run/<unit>.sock http://localhost/health on the server (root): no proxy, no header."""
    with through_socket(create_app) as local:
        body = local.get("/health").json()
    assert body["service"] == "hyperchat-api" and body["environment"] == "test" and body["release"]
    assert body["database"] == {"label": "DEV", "status": "disabled", "pools": {}}


@pytest.mark.parametrize("headers, expected", [
    ([], LOCAL),
    ([(b"x-forwarded-for", b"203.0.113.9")], ("203.0.113.9", 0)),
    ([(b"x-forwarded-for", b"10.0.0.1, 127.0.0.1"), (b"x-forwarded-for", b"198.51.100.4")], ("198.51.100.4", 0)),
    ([(b"x-forwarded-for", b"2001:db8::1")], ("2001:db8::1", 0)),
    ([(b"x-forwarded-for", b"203.0.113.9, ")], ("203.0.113.9", 0)),  # an empty trailing hop is ignored
    ([(b"x-forwarded-for", b"203.0.113.9:443")], None),  # nginx never sends a port: refuse rather than guess
    ([(b"x-forwarded-for", b"evil")], None),
    ([(b"x-real-ip", b"127.0.0.1")], LOCAL),  # X-Real-IP is never read: a header-less socket peer is local
])
def test_the_right_most_hop_of_a_socket_peer_is_the_client(headers, expected):
    assert forwarded_client({"headers": headers}) == expected


def test_x_forwarded_proto_counts_only_from_the_socket():
    seen = []

    async def app(scope, receive, send):
        seen.append((scope["client"], scope["scheme"]))
    asgi = UnixSocketProxyHeaders(app)
    hdr = [(b"x-forwarded-for", b"203.0.113.9"), (b"x-forwarded-proto", b"https")]
    asyncio.run(asgi({"type": "http", "client": None, "scheme": "http", "headers": hdr}, None, None))
    asyncio.run(asgi({"type": "http", "client": ("198.51.100.7", 1), "scheme": "http", "headers": hdr}, None, None))
    asyncio.run(asgi({"type": "websocket", "client": None, "scheme": "ws", "headers": hdr}, None, None))
    asyncio.run(asgi({"type": "http", "client": None, "scheme": "http", "headers": hdr[1:]}, None, None))
    assert seen == [(("203.0.113.9", 0), "https"), (("198.51.100.7", 1), "http"), (("203.0.113.9", 0), "wss"),
                    (LOCAL, "http")]  # a header-less local call keeps its own scheme


# ── 3. real Nginx in front of a real Uvicorn process on a Unix socket ───────────

def non_loopback_ipv4() -> str | None:
    """This machine's primary IPv4 address (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("203.0.113.1", 9))
            ip = s.getsockname()[0]
        except OSError:
            return None
    return None if ip.startswith("127.") or ip == "0.0.0.0" else ip


def free_port(host: str) -> int:
    with socket.socket() as s:
        s.bind((host, 0))
        return s.getsockname()[1]


def wait_for(url: str, seconds: float = 20.0, uds: str | None = None) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            with httpx.Client(transport=httpx.HTTPTransport(uds=uds), timeout=1.0) as client:
                client.get(url)
            return
        except httpx.HTTPError:
            time.sleep(0.2)
    raise AssertionError(f"{url} did not come up")


@pytest.fixture
def real_chain(tmp_path):
    nginx = shutil.which("nginx") or next((p for p in ("/usr/sbin/nginx", "/usr/local/sbin/nginx")
                                           if os.access(p, os.X_OK)), None)
    public_ip = non_loopback_ipv4()
    if nginx is None or public_ip is None or sys.platform == "win32":
        pytest.skip("needs an nginx binary and a non-loopback IPv4 address (runs in CI)")
    front = free_port(public_ip)
    upstream = str(tmp_path / "api.sock")
    unit_flags = exec_start(UNITS[1]).split("app.main:app", 1)[1].split()
    flags = []  # the production unit's flags, with this test's socket instead of systemd's fd 3 and a single worker
    skip = {"--fd": 2, "--workers": 2}
    i = 0
    while i < len(unit_flags):
        if unit_flags[i] in skip:
            i += skip[unit_flags[i]]
            continue
        flags.append(unit_flags[i])
        i += 1
    env = {**os.environ, "HYPERCHAT_DB_ENABLED": "false", "HYPERCHAT_APP_ENV": "test"}
    api = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", *flags, "--uds", upstream],
                           cwd=ROOT / "backend", env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for d in ("logs", "cb", "px", "fc", "uw", "sc"):
        (tmp_path / d).mkdir()
    headers = "\n            ".join(proxy_headers(PROD_SITE))  # the production site's own forwarding directives
    (tmp_path / "nginx.conf").write_text(f"""
pid {tmp_path}/nginx.pid;
error_log {tmp_path}/logs/error.log warn;
events {{}}
http {{
    access_log off;
    client_body_temp_path {tmp_path}/cb; proxy_temp_path {tmp_path}/px; fastcgi_temp_path {tmp_path}/fc;
    uwsgi_temp_path {tmp_path}/uw; scgi_temp_path {tmp_path}/sc;
    server {{
        listen {public_ip}:{front};
        location / {{
            proxy_pass http://unix:{upstream}:;
            proxy_http_version 1.1;
            {headers}
        }}
    }}
}}
""", encoding="utf-8")
    proxy = None
    try:
        wait_for("http://localhost/health", uds=upstream)
        proxy = subprocess.Popen([nginx, "-e", str(tmp_path / "logs/startup.log"), "-p", str(tmp_path),
                                  "-c", str(tmp_path / "nginx.conf"), "-g", "daemon off;"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_for(f"http://{public_ip}:{front}/health")
        yield {"front": f"http://{public_ip}:{front}", "socket": upstream, "client": public_ip}
    finally:
        for process in (proxy, api):
            if process is not None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()


def test_real_nginx_and_uvicorn_never_treat_a_forged_header_as_local(real_chain):
    """Real Nginx (production forwarding directives) -> real Uvicorn on a Unix socket (production flags) -> the app,
    requested from a non-loopback address of this machine, with and without an attacker-supplied X-Forwarded-For."""
    transport = httpx.HTTPTransport(local_address=real_chain["client"])  # the request comes from a non-loopback address
    with httpx.Client(transport=transport, timeout=5.0) as client:
        for headers in ({}, {"X-Forwarded-For": "127.0.0.1"}, {"X-Forwarded-For": "::1, 127.0.0.1"},
                        {"X-Real-IP": "127.0.0.1", "X-Forwarded-For": "127.0.0.1"}):
            assert_public(client.get(f"{real_chain['front']}/health", headers=headers))
    with httpx.Client(transport=httpx.HTTPTransport(uds=real_chain["socket"]), timeout=5.0) as on_socket:
        local = on_socket.get("http://localhost/health").json()  # the deploy check: curl --unix-socket
    assert local["environment"] == "test" and local["release"] and local["database"]["label"] == "DEV"
