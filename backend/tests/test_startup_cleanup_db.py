"""A startup check that fails after the database pools opened must still let the API exit: the pools are closed and
the error reaches the caller (before this fix the pools' open tasks made shutdown hang until pytest's limit)."""

import time

import pytest
from fastapi.testclient import TestClient

from tests.integration import requires_db

pytestmark = requires_db


def test_a_failed_hardening_check_closes_the_pools_and_exits(env, monkeypatch):
    import app.main as main
    from app.core.config import get_settings
    from app.payments.switch import PreconditionError

    monkeypatch.setenv("HYPERCHAT_PAYMENT_ACCOUNTING_ENABLED", "true")
    get_settings.cache_clear()
    application = main.create_app()
    seen = {}

    async def missing_hardening(factory):
        seen["pools"] = dict(application.state.db._pools)  # opened, as in a real start
        async with factory() as conn:  # the check really used a connection
            await conn.execute("SELECT 1")
        raise PreconditionError("lacks migration 0035 (test)")

    monkeypatch.setattr(main, "require_hardening", missing_hardening)
    started = time.monotonic()
    with pytest.raises(PreconditionError, match="lacks migration 0035"), TestClient(application):
        pass
    assert time.monotonic() - started < 30
    assert seen["pools"] and all(pool.closed for pool in seen["pools"].values()), seen
    assert application.state.db._pools == {}
