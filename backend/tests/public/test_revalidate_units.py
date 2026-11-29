"""G7 (PDP v2.0 section 5.6): the worker asks the Next.js app to revalidate a changed creator's page. The frontend is an
httpx MockTransport; the database read is replaced (test_revalidate_db runs it)."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.public import revalidate as rv

NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)
SECRET = "s" * 40
URL = "https://hyperchat.space/api/revalidate"


class Loop(rv.Revalidator):
    def __init__(self, handler) -> None:
        self.requests: list[httpx.Request] = []

        def transport(request):
            self.requests.append(request)
            return handler(request)
        super().__init__(None, httpx.AsyncClient(transport=httpx.MockTransport(transport)), url=URL, secret=SECRET,
                         poll_seconds=1)
        self.rows: list[tuple[str, datetime]] = []
        self.now = NOW

    async def _changed(self):
        return list(self.rows), self.now


def ok(request):
    return httpx.Response(200, json={"revalidated": True})


def test_a_changed_creator_is_posted_once_with_the_bearer_secret_and_its_slug():
    loop = Loop(ok)
    loop.rows = [("tsukii", NOW - timedelta(seconds=3))]
    assert asyncio.run(loop.run_once()) == {"tsukii": "revalidated"}
    [request] = loop.requests
    assert (request.method, str(request.url)) == ("POST", URL)
    assert request.headers["Authorization"] == f"Bearer {SECRET}"
    assert json.loads(request.content) == {"slug": "tsukii"}
    assert asyncio.run(loop.run_once()) == {} and len(loop.requests) == 1  # the same change: not again
    loop.rows = [("tsukii", NOW - timedelta(seconds=1))]  # a newer change
    assert asyncio.run(loop.run_once()) == {"tsukii": "revalidated"} and len(loop.requests) == 2


def test_a_slug_the_creator_page_does_not_serve_is_never_posted():
    loop = Loop(ok)
    loop.rows = [("Ankit Testing", NOW), ("-x", NOW), ("a" * 65, NOW), ("ok-1", NOW)]
    assert asyncio.run(loop.run_once()) == {"ok-1": "revalidated"} and len(loop.requests) == 1


def test_a_failure_is_retried_on_the_next_passes_then_dropped_after_five_attempts():
    loop = Loop(lambda r: httpx.Response(503))
    loop.rows = [("sensei", NOW - timedelta(seconds=3))]
    for _ in range(rv.MAX_ATTEMPTS - 1):
        assert asyncio.run(loop.run_once()) == {"sensei": "retry"}
    assert asyncio.run(loop.run_once()) == {"sensei": "dropped"}
    assert asyncio.run(loop.run_once()) == {} and len(loop.requests) == rv.MAX_ATTEMPTS


def test_a_redirect_is_a_failure_and_never_followed():
    loop = Loop(lambda r: httpx.Response(308, headers={"Location": "https://evil.example/x"}))
    loop.rows = [("tsukii", NOW)]
    assert asyncio.run(loop.run_once()) == {"tsukii": "retry"} and len(loop.requests) == 1


def test_an_unreachable_frontend_is_retried_and_never_raises():
    def down(request):
        raise httpx.ConnectError("down", request=request)
    loop = Loop(down)
    loop.rows = [("tsukii", NOW)]
    assert asyncio.run(loop.run_once()) == {"tsukii": "retry"}


def test_the_secret_is_never_logged(caplog):
    caplog.set_level(logging.DEBUG)
    loop = Loop(lambda r: httpx.Response(401))
    loop.rows = [("tsukii", NOW)]
    for _ in range(rv.MAX_ATTEMPTS):
        asyncio.run(loop.run_once())
    text = caplog.text + repr([r.__dict__ for r in caplog.records])
    assert SECRET not in text and "tsukii" in text


def test_changes_older_than_the_look_back_are_forgotten():
    loop = Loop(ok)
    loop.rows = [("tsukii", NOW - timedelta(minutes=1))]
    asyncio.run(loop.run_once())
    assert "tsukii" in loop.posted
    loop.rows, loop.now = [], NOW + rv.LOOKBACK
    asyncio.run(loop.run_once())
    assert loop.posted == {}


@pytest.mark.parametrize("url", ["http://hyperchat.space/api/revalidate", "https://u:p@hyperchat.space/r",
                                 "https://hyperchat.space/r?x=1", "ftp://hyperchat.space/r", "hyperchat.space/r"])
def test_the_url_must_be_https_or_localhost_http(url):
    with pytest.raises(ValidationError, match="HYPERCHAT_FRONTEND_REVALIDATE_URL"):
        Settings(frontend_revalidate_url=url)


def test_the_loop_needs_both_the_url_and_a_32_character_secret():
    assert Settings().frontend_revalidate_configured is False
    assert Settings(frontend_revalidate_url=URL).frontend_revalidate_configured is False
    assert Settings(frontend_revalidate_url=URL, frontend_revalidate_secret=SECRET).frontend_revalidate_configured
    assert Settings(frontend_revalidate_url="http://127.0.0.1:3000/api/revalidate",
                    frontend_revalidate_secret=SECRET).frontend_revalidate_configured
    with pytest.raises(ValidationError, match="at least 32"):
        Settings(frontend_revalidate_url=URL, frontend_revalidate_secret="short")
    assert SECRET not in repr(Settings(frontend_revalidate_url=URL, frontend_revalidate_secret=SECRET))


def test_a_trickling_or_huge_answer_never_holds_the_loop(monkeypatch):
    """Run-6 hardening: only the status is read (never the body), within one overall deadline."""
    monkeypatch.setattr(rv, "DEADLINE_SECONDS", 0.2)

    async def trickle():
        while True:
            await asyncio.sleep(0.05)
            yield b" "

    async def slow_headers(request):
        await asyncio.sleep(5)
        return httpx.Response(200)
    loop = Loop(lambda r: httpx.Response(200, content=trickle()))
    loop.rows = [("ankit", NOW)]
    assert asyncio.run(loop.run_once()) == {"ankit": "revalidated"}  # 2xx is done; the body is never read
    loop = Loop(slow_headers)
    loop.rows = [("ankit", NOW)]
    assert asyncio.run(loop.run_once()) == {"ankit": "retry"}
