"""Register P-3 (W2): Cloudflare's CF-IPCountry and CF-Connecting-IP count only behind the trust gate (off by default)
and only when nginx's hop (the one address a client cannot forge) is a Cloudflare edge. Everything else: the client
address as before, and no trusted country (unknown: Razorpay only)."""

import asyncio

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.core.proxy import LOCAL, UnixSocketProxyHeaders
from app.payments.stripe import CloudflareCountry, gateways

EDGE, EDGE6, VIEWER = "162.158.1.2", "2606:4700::1", "203.0.113.9"


def run(headers, *, gate=True, client=None, kind="http"):
    """One request through the middleware: (scope client, the country CloudflareCountry reports inside the request,
    the gateways routing then allows)."""
    seen = []

    async def app(scope, receive, send):
        country = await CloudflareCountry().country(None)
        seen.append((scope["client"], country, gateways(country)))
    asgi = UnixSocketProxyHeaders(app, cloudflare=gate)
    raw = [(k.encode(), v.encode()) for k, v in headers]
    asyncio.run(asgi({"type": kind, "client": client, "scheme": "http", "headers": raw}, None, None))
    return seen[0]


def via(edge=EDGE, viewer=VIEWER, country="US"):
    out = [("x-forwarded-for", f"198.51.100.200, {edge}")]
    if viewer is not None:
        out.append(("cf-connecting-ip", viewer))
    if country is not None:
        out.append(("cf-ipcountry", country))
    return out


@pytest.mark.parametrize("kind", ["http", "websocket"])
def test_the_valid_cloudflare_path_gives_the_viewer_and_the_country(kind):
    assert run(via(), kind=kind) == ((VIEWER, 0), "US", ("stripe", "razorpay"))
    assert run(via(edge=EDGE6, viewer="2001:db8::7", country="DE"))[:2] == (("2001:db8::7", 0), "DE")
    assert run(via(country="IN"))[1:] == ("IN", ("razorpay",))


def test_the_hops_nginx_sends_with_and_without_the_cloudflare_snippet():
    """deploy/nginx: X-Forwarded-For is "<client's own>, <address after any rewrite>, <TCP peer>"."""
    cf = [("cf-connecting-ip", VIEWER), ("cf-ipcountry", "US")]
    proxied = [("x-forwarded-for", f"{VIEWER}, {VIEWER}, {EDGE}"), *cf]  # Cloudflare sends the viewer, nginx restores it
    assert run(proxied)[:2] == ((VIEWER, 0), "US")
    direct = [("x-forwarded-for", f"{EDGE}, 198.51.100.4, 198.51.100.4"), *cf]  # claims an edge and both headers
    assert run(direct)[:2] == run(direct, gate=False)[:2] == (("198.51.100.4", 0), None)
    assert run(proxied, gate=False)[1] is None


def test_gate_off_ignores_every_cloudflare_header():
    assert run(via(), gate=False) == ((EDGE, 0), None, ("razorpay",))
    assert Settings(_env_file=None).cloudflare_trust_enabled is False  # off by default


@pytest.mark.parametrize("headers, client", [
    (via(edge="198.51.100.4"), None),  # straight to the origin, spoofing both headers
    ([("cf-connecting-ip", VIEWER), ("cf-ipcountry", "US")], None),  # local socket call, no hop: never forwarded
    (via(), ("198.51.100.7", 1)),  # a TCP peer's headers are never read
    ([("x-forwarded-for", f"{EDGE}, 198.51.100.4"), ("cf-connecting-ip", VIEWER), ("cf-ipcountry", "US")], None),
])
def test_a_spoofed_header_from_outside_cloudflare_is_unknown(headers, client):
    got_client, country, allowed = run(headers, client=client)
    assert (country, allowed) == (None, ("razorpay",))
    assert got_client in (("198.51.100.4", 0), ("198.51.100.7", 1), LOCAL)  # never the claimed viewer


@pytest.mark.parametrize("value", ["XX", "T1", "us", "USA", "", "U1", "US,DE"])
def test_unknown_or_malformed_countries_are_unknown(value):
    assert run(via(country=value)) == ((VIEWER, 0), None, ("razorpay",))


def test_missing_or_duplicate_country_is_unknown():
    assert run(via(country=None))[1] is None
    assert run(via() + [("cf-ipcountry", "DE")])[1] is None


@pytest.mark.parametrize("viewer", [None, "evil", f"{VIEWER}, 198.51.100.1", "203.0.113.9:443"])
def test_a_missing_or_malformed_viewer_address_stays_unknown(viewer):
    assert run(via(viewer=viewer)) == (None, None, ("razorpay",))
    assert run(via() + [("cf-connecting-ip", "198.51.100.1")]) == (None, None, ("razorpay",))  # duplicate


def test_a_cloudflare_address_as_the_viewer_gives_no_country():
    # a Worker or another zone's subrequest: the address is kept (per-IP limits), the country is not trusted
    assert run(via(viewer="2a06:98c0:3600::103")) == (("2a06:98c0:3600::103", 0), None, ("razorpay",))


def test_the_country_never_leaks_outside_its_request():
    run(via())
    assert asyncio.run(CloudflareCountry().country(None)) is None


def test_the_gate_and_a_fixed_country_are_never_set_together():
    assert Settings(_env_file=None, cloudflare_trust_enabled=True).cloudflare_trust_enabled
    with pytest.raises(ValidationError):
        Settings(_env_file=None, cloudflare_trust_enabled=True, payment_static_country="US")


@pytest.mark.parametrize("gate", ["true", "false"])
def test_the_app_wires_the_gate_into_the_middleware(monkeypatch, gate):
    from app.core.config import get_settings
    from app.main import create_app
    for name, value in (("DB_ENABLED", "false"), ("APP_ENV", "test"), ("CLOUDFLARE_TRUST_ENABLED", gate)):
        monkeypatch.setenv(f"HYPERCHAT_{name}", value)
    get_settings.cache_clear()
    try:
        application = create_app()
        [proxy] = [m for m in application.user_middleware if m.cls is UnixSocketProxyHeaders]
        assert proxy.kwargs == {"cloudflare": gate == "true"}  # (payments, and its country seam, need a database)
    finally:
        get_settings.cache_clear()
