"""A logo upload whose database answer is lost (Partner Program 11.14), without a database: which objects stay stored."""

import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS

import pytest

from app.agency import profile
from app.storage.memory import InMemoryObjectStore

AGENCY = "12345678-1234-1234-1234-123456789abc"
OLD, NEW = (profile.LOGO_KEY.format(agency=AGENCY, sha=c * 64) for c in "ab")


class Database:
    """One agency's profile row. `outcome`: what the first connection meets when it sets the logo."""

    def __init__(self, outcome: str, lock_free: bool = True, reachable: bool = True):
        self.outcome, self.lock_free, self.reachable = outcome, lock_free, reachable
        self.live, self.used = [{"key": OLD}], 0

    @asynccontextmanager
    async def connection(self):
        self.used += 1
        if self.used > 1 and not self.reachable:
            raise ConnectionError("no connection")
        yield Connection(self, first=self.used == 1)


class Connection:
    def __init__(self, db: Database, first: bool):
        self.db, self.first, self.closed = db, first, False

    def cursor(self, **_):
        return Cursor(self)

    async def execute(self, sql, params):
        cur = Cursor(self)
        await cur.execute(sql, params)
        return cur

    async def set_autocommit(self, _):
        pass

    async def close(self):
        self.closed = True


class Cursor:
    def __init__(self, conn: Connection):
        self.conn, self.answer = conn, None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def execute(self, sql, params):
        db = self.conn.db
        if self.conn.closed:
            raise ConnectionError("the connection is closed")
        if "advisory" in sql:
            self.answer = (self.conn.first or db.lock_free,)
        elif "SELECT logo_variants" in sql:
            self.answer = (db.live,)
        else:
            assert "agency_profile_logo_set" in sql and self.conn.first
            if db.outcome == "refused by the server":  # rolled back; the connection still works
                raise RuntimeError("statement timeout")
            if db.outcome == "committed":
                db.live = params[1].obj
            self.conn.closed = True
            raise ConnectionError("the answer was lost")

    async def fetchone(self):
        return self.answer


@pytest.fixture
def upload(monkeypatch):
    """One upload of NEW over OLD that fails in the database call; answers the objects stored afterwards."""
    async def allowed(*_):
        return True

    async def body(*_):
        return b"image"

    monkeypatch.setattr(profile, "agency_auth", lambda _: NS(limiter=NS(hit_rate_limit=allowed)))
    monkeypatch.setattr(profile, "_read_body", body)
    monkeypatch.setattr(profile, "process", lambda *_: NS(variants=[NS(sha256="b" * 64, width=1, height=1, data=b"new")]))

    async def go(db: Database) -> set[str]:
        store = InMemoryObjectStore()
        await store.put_object(OLD, b"old", content_type="image/webp", cache_control="private")
        request = NS(headers={"content-type": "image/png", "content-length": "5"},
                     app=NS(state=NS(db=db, uploads=NS(store=store))))
        with pytest.raises((ConnectionError, RuntimeError)):
            await profile.upload_logo(request, NS(agency_id=AGENCY, account_id=AGENCY))
        return set(store.objects)
    return lambda db: asyncio.run(go(db))


@pytest.mark.parametrize("outcome, stays", [
    ("committed", {NEW}),               # the row names the new logo: it stays, the replaced one goes
    ("not committed", {OLD}),
    ("refused by the server", {OLD}),   # read on the same connection, which still holds the logo lock
])
def test_only_the_objects_the_row_does_not_name_are_deleted(upload, outcome, stays):
    assert upload(Database(outcome)) == stays


@pytest.mark.parametrize("db", [
    Database("committed", reachable=False),
    Database("committed", lock_free=False),      # the lost connection's statement, or another upload, may still write
    Database("not committed", lock_free=False),
])
def test_nothing_is_deleted_and_a_line_is_logged_while_the_outcome_is_unknown(upload, db, caplog):
    with caplog.at_level(logging.WARNING):
        assert upload(db) == {OLD, NEW}
    record = next(r for r in caplog.records if getattr(r, "security_event", "") == "agency_logo_cleanup_failed")
    assert record.reason == "outcome_unknown" and record.agency_id == AGENCY and OLD not in caplog.text
