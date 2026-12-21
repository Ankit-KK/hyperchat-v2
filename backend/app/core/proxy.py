"""The client address behind nginx (security audit run-5, NV5-2).

The API no longer listens on loopback TCP. systemd owns a Unix socket (deploy/systemd/hyperchat-api.socket,
hyperchat-prod-api.socket) as root:www-data 0660 and hands it to uvicorn as fd 3, so only nginx (group www-data) and
root can connect; another OS user on the shared VPS, the DEV user included, cannot. 127.0.0.1 is shared by every local
user and identified nothing.

A Unix-socket peer has no address (uvicorn sets scope["client"] to None), and uvicorn's own --proxy-headers ignores
such a peer, so this middleware is where the address is decided:
  * a Unix-socket peer that sends X-Forwarded-For is nginx: the right-most hop is the address nginx appended
    ($proxy_add_x_forwarded_for ends in $remote_addr), whatever the client put before it. A malformed hop is never
    used; the address then stays unknown (every such request shares one rate-limit bucket).
  * a Unix-socket peer without the header is a direct local call by root or nginx's group (the deploy checks:
    curl --unix-socket ... /health), recorded as 127.0.0.1, so /health shows them the release details as before.
    A request nginx forwarded is marked (forwarded()), so it is never such a local call, even when nginx's hop is
    127.0.0.1 because the client connected to nginx from this machine (run-6 NV6-1).
  * a TCP peer (a development server, the test client) keeps its own address; its headers are never read.
X-Forwarded-Proto is taken only from the same trusted peer.

Cloudflare (register P-3, workstream W2; docs/operations/cloudflare-country-validation.md): OFF unless
HYPERCHAT_CLOUDFLARE_TRUST_ENABLED is set, and then only for a request whose nginx-appended hop (the one address a
client cannot forge) is a Cloudflare edge address (CLOUDFLARE_RANGES):
  * the client becomes CF-Connecting-IP (exactly one, a valid address), so every per-IP limit, HTTP and WebSocket,
    keeps counting per viewer; anything else leaves the address unknown, as a malformed hop does;
  * CF-IPCountry (exactly one, two upper-case letters, never XX or T1) becomes the trusted country for this request
    (cloudflare_country()). Every other request has no trusted country: unknown, Razorpay only.
Range membership alone is NOT proof the request came through OUR zone: any Cloudflare customer can reach the origin
from these ranges. The gate may be turned on only after V-CF step (1) locks the origin to our zone (Authenticated
Origin Pulls with our own certificate, plus the origin firewall). A Tunnel's hop is loopback, so this code never
trusts it.
"""

import ipaddress
import re
from contextvars import ContextVar

LOCAL = ("127.0.0.1", 0)
_SCHEMES = {"http", "https"}
FORWARDED = "hyperchat.forwarded"  # scope key: the address came from nginx's X-Forwarded-For
# Cloudflare's published edge ranges (https://www.cloudflare.com/ips-v4/ and /ips-v6/, fetched 2026-12-05).
# shortcut: a fixed list; re-check it against the live lists at V-CF step (3) and whenever Cloudflare announces a change
# (a missing range fails safe for the country, but makes that edge's viewers share one rate-limit address).
CLOUDFLARE_RANGES = tuple(ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18", "108.162.192.0/18",
    "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32", "2405:8100::/32", "2a06:98c0::/29",
    "2c0f:f248::/32"))
_COUNTRY = re.compile(r"^[A-Z]{2}\Z")
_UNKNOWN_COUNTRIES = {"XX", "T1"}  # Cloudflare: no country data, Tor exit (T1 fails the pattern anyway)
_cf_country: ContextVar[str | None] = ContextVar("hyperchat_cf_country", default=None)


def limit_address(address: str | None) -> str:
    """What a limit per client address counts: an IPv4 address, or the /64 block of an IPv6 address (one connection
    usually gets a whole block, so single addresses would hand out as many fresh limits as one likes). Logs and stored
    addresses keep the full address. Anything that is no address comes back as it is."""
    try:
        ip = ipaddress.ip_address(address or "")
    except ValueError:
        return str(address)
    if ip.version == 4 or ip.ipv4_mapped:
        return str(ip if ip.version == 4 else ip.ipv4_mapped)
    return str(ipaddress.ip_network((int(ip) >> 64 << 64, 64)))


def cloudflare_country() -> str | None:
    """The country Cloudflare reported for the current request, only when it provably came from a Cloudflare edge
    with the gate on; otherwise None (unknown: Razorpay only)."""
    return _cf_country.get()


def _cloudflare_edge(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return any(ip in net for net in CLOUDFLARE_RANGES if net.version == ip.version)


def _single(scope, name: bytes) -> str | None:
    values = _header(scope, name)
    return values[0].strip() if len(values) == 1 and "," not in values[0] else None


def cloudflare_client(scope) -> tuple[tuple[str, int] | None, str | None]:
    """For a request whose nginx hop is a Cloudflare edge: (the viewer's address or None, the trusted country or None)."""
    try:
        viewer = str(ipaddress.ip_address(_single(scope, b"cf-connecting-ip") or ""))
    except ValueError:
        return None, None
    country = _single(scope, b"cf-ipcountry")
    if not country or not _COUNTRY.match(country) or country in _UNKNOWN_COUNTRIES or _cloudflare_edge(viewer):
        country = None  # a Cloudflare address as the viewer is a Worker or another zone's subrequest: no country
    return (viewer, 0), country


def forwarded(scope) -> bool:
    """True for a request nginx forwarded (whatever address it appended): never a local deploy check."""
    return bool(scope.get(FORWARDED))


def _header(scope, name: bytes) -> list[str]:
    return [v.decode("latin1") for n, v in scope.get("headers") or () if n == name]


def forwarded_client(scope) -> tuple[str, int] | None:
    """The address of a Unix-socket peer's request: the right-most X-Forwarded-For hop, LOCAL, or None."""
    hops = [h.strip() for value in _header(scope, b"x-forwarded-for") for h in value.split(",")]
    hops = [h for h in hops if h]
    if not hops:
        return LOCAL
    try:
        return (str(ipaddress.ip_address(hops[-1])), 0)
    except ValueError:
        return None


class UnixSocketProxyHeaders:
    def __init__(self, app, cloudflare: bool = False) -> None:
        self.app, self.cloudflare = app, cloudflare  # cloudflare: HYPERCHAT_CLOUDFLARE_TRUST_ENABLED (default off)

    async def __call__(self, scope, receive, send):
        country = None
        if scope["type"] in ("http", "websocket") and not scope.get("client"):
            scope["client"] = forwarded_client(scope)
            scope[FORWARDED] = scope["client"] is not LOCAL
            if self.cloudflare and scope[FORWARDED] and scope["client"] and _cloudflare_edge(scope["client"][0]):
                scope["client"], country = cloudflare_client(scope)
            proto = (_header(scope, b"x-forwarded-proto") or [""])[-1].strip().lower()
            if scope["client"] is not LOCAL and proto in _SCHEMES:
                scope["scheme"] = proto if scope["type"] == "http" else proto.replace("http", "ws")
        token = _cf_country.set(country)  # always set, so nothing leaks between requests
        try:
            await self.app(scope, receive, send)
        finally:
            _cf_country.reset(token)
