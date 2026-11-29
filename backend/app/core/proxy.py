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
"""

import ipaddress

LOCAL = ("127.0.0.1", 0)
_SCHEMES = {"http", "https"}
FORWARDED = "hyperchat.forwarded"  # scope key: the address came from nginx's X-Forwarded-For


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
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and not scope.get("client"):
            scope["client"] = forwarded_client(scope)
            scope[FORWARDED] = scope["client"] is not LOCAL
            proto = (_header(scope, b"x-forwarded-proto") or [""])[-1].strip().lower()
            if scope["client"] is not LOCAL and proto in _SCHEMES:
                scope["scheme"] = proto if scope["type"] == "http" else proto.replace("http", "ws")
        await self.app(scope, receive, send)
