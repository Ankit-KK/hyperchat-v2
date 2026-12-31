"""Text that PostgreSQL cannot store answers 400, and every other data error stays a 500. No database: the app's own
routes, services and SQL run on a connection that hands the parameters to psycopg's real adaptation."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.adapt import PyFormat, Transformer

from app.auth.repository import AuthRepository
from app.auth.service import AuthService
from app.core.config import Settings
from app.main import create_app
from app.public.repository import PublicRepository
from app.public.service import PublicService, encode_slug_cursor

FRONT = "https://hyperchat.test"
LIST = "/api/v1/public/streamers"
MARK = "input-mark"  # part of every refused value: it must not reach a log line


class _Repo(AuthRepository):
    async def hit_rate_limit(self, key, bucket, limit, window) -> bool:
        return True


@pytest.fixture
def client():
    failure = SimpleNamespace(error=None)

    class Cursor:
        async def execute(self, sql, params=()):
            if failure.error:
                raise failure.error
            Transformer().dump_sequence(list(params), [PyFormat.AUTO] * len(params))

        async def fetchall(self):
            return []

    class Connection:
        @asynccontextmanager
        async def cursor(self, **_):
            yield Cursor()

    @asynccontextmanager
    async def connection():
        yield Connection()

    app = create_app()
    app.state.public = PublicService(PublicRepository(connection))
    app.state.auth = AuthService(Settings(db_enabled=False, auth_secret="test-only-" + "x" * 32, frontend_url=FRONT),
                                 _Repo(connection), None, None)
    client = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
    client.failure = failure
    return client


@pytest.mark.parametrize("call", [
    lambda c: c.get(LIST, params={"q": MARK + "\0"}),
    lambda c: c.get(LIST, params={"cursor": encode_slug_cursor(MARK + "\0")}),
    lambda c: c.post("/api/v1/auth/login", headers={"origin": FRONT},
                     json={"email": MARK + "\0@authtest.invalid", "password": "Some-Pass-42"}),
], ids=["q", "cursor", "login email"])
def test_a_nul_character_answers_400_and_is_logged_without_the_value(client, caplog, call):
    r = call(client)
    assert (r.status_code, r.json()) == (400, {"error": "Invalid input"})
    events = [x for x in caplog.records if getattr(x, "security_event", None) == "nul_character_refused"]
    assert len(events) == 1
    assert MARK not in json.dumps([vars(x) for x in caplog.records if x.name.startswith("hyperchat")], default=str)


def test_the_same_requests_without_it_are_answered_as_before(client):
    assert client.get(LIST, params={"q": MARK, "cursor": encode_slug_cursor(MARK)}).status_code == 200


@pytest.mark.parametrize("error", [
    psycopg.errors.NumericValueOutOfRange("numeric field overflow"),
    psycopg.errors.DivisionByZero("division by zero"),
    psycopg.errors.InvalidTextRepresentation("invalid input syntax"),
    psycopg.DataError("timestamp too large (after year 10K)"),
], ids=lambda e: str(e))
def test_every_other_data_error_stays_a_500(client, caplog, error):
    client.failure.error = error
    assert client.get(LIST).status_code == 500
    assert not [x for x in caplog.records if getattr(x, "security_event", None) == "nul_character_refused"]
