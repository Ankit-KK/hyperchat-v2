"""0078 hardening: a confirmation link that records an agency invitation is never sent without the agency's name.
create_confirm_token raises inside its transaction, so the link is rolled back and no email goes out. No database:
the database's own trigger makes this unreachable today, so a fake connection plays the impossible answer."""

import asyncio
from contextlib import asynccontextmanager

import pytest

from app.public.signups import SignupRepository


class _Cursor:
    def __init__(self, answers):
        self.answers, self.sql = list(answers), []

    async def execute(self, sql, params=None):
        self.sql.append(sql)

    async def fetchone(self):
        return self.answers.pop(0)


def _repo(answers):
    cur, seen = _Cursor(answers), {}

    class _Conn:
        @asynccontextmanager
        async def transaction(self):
            try:
                yield
            except BaseException as exc:
                seen["rolled_back"] = exc
                raise

        @asynccontextmanager
        async def cursor(self, **_):
            yield cur

    @asynccontextmanager
    async def factory():
        yield _Conn()
    return SignupRepository(factory), cur, seen


def test_a_named_link_without_an_agency_name_rolls_back_and_sends_nothing():
    repo, cur, seen = _repo([("a@example.test",), (True,), (None,)])
    with pytest.raises(RuntimeError, match="without an agency name"):
        asyncio.run(repo.create_confirm_token("00000000-0000-0000-0000-000000000001", "0" * 64, 30))
    assert isinstance(seen.get("rolled_back"), RuntimeError)  # raised inside the transaction: the link is gone


def test_a_named_link_returns_the_agency_and_a_plain_link_none():
    repo, _, seen = _repo([("a@example.test",), (True,), ("Acme Agency",)])
    assert asyncio.run(repo.create_confirm_token("00000000-0000-0000-0000-000000000001", "0" * 64, 30)) == (
        "a@example.test", "Acme Agency")
    repo, cur, _ = _repo([("a@example.test",), (False,)])
    assert asyncio.run(repo.create_confirm_token("00000000-0000-0000-0000-000000000001", "0" * 64, 30)) == (
        "a@example.test", None)
    assert not any("agency_signup_context_agency" in s for s in cur.sql) and "rolled_back" not in seen
