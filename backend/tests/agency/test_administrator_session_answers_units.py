"""What the API makes of the database's "not signed in" (migration 9027), without a database."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.auth.service import AuthError
from app.core.errors import ApiError
from app.kyc.service import KycService
from app.routers import agency_invitations, agency_portal, agency_termination

ID = "11111111-1111-4111-8111-111111111111"
ADMIN = SimpleNamespace(user=SimpleNamespace(id=ID), session=SimpleNamespace(id=ID))


def request(answer):
    """A request whose database gives this one answer; `.rolled_back` says whether its transaction was undone."""
    seen = SimpleNamespace(rolled_back=False)

    class Cursor:
        async def execute(self, sql, args=()):
            pass

        async def fetchone(self):
            return (answer,)

    class Connection:
        @asynccontextmanager
        async def cursor(self, **_):
            yield Cursor()

        @asynccontextmanager
        async def transaction(self):
            try:
                yield
            except BaseException:
                seen.rolled_back = True
                raise

    @asynccontextmanager
    async def connection():
        yield Connection()

    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=SimpleNamespace(connection=connection))),
                           seen=seen)


def test_two_agency_decisions_say_that_an_administrator_must_be_signed_in():
    for decide in (
            lambda r: agency_termination._decide(r, ADMIN, ID, "refuse", "x", None),
            lambda r: agency_invitations.resolve_affiliation(
                ID, agency_invitations.AffiliationDecision(decision="refuse", note="x"), r, ADMIN, None)):
        r = request("not_authorized")
        with pytest.raises(AuthError) as refused:
            asyncio.run(decide(r))
        assert (refused.value.status, refused.value.error, refused.value.reason) == (
            403, "Only an administrator who is signed in can decide this", "not_authorized")
        assert r.seen.rolled_back  # a passkey presented with it stays unspent


@pytest.mark.parametrize("withdrawn", [True, False])
def test_a_refused_withdrawal_of_an_undelivered_link_is_logged(monkeypatch, withdrawn):
    logged = []
    monkeypatch.setattr(agency_portal, "security_event", lambda name, **fields: logged.append((name, fields)))
    asyncio.run(agency_portal._withdraw(request(withdrawn), ID, ID))
    assert logged == ([] if withdrawn else [
        ("agency_owner_invite_withdraw_failed", {"level": 40, "reason": "refused", "invite_id": ID})])


def test_a_kyc_refresh_whose_administrator_signed_out_meanwhile_is_refused_not_reported_as_done(monkeypatch):
    async def value(result):
        return result

    repo = SimpleNamespace(sessions=lambda user_id: value([{"environment": "sandbox", "session_id": ID}]),
                           clock=lambda: value(datetime.now(UTC)), refresh=lambda *a: value("not_authorized"))
    service = object.__new__(KycService)
    client = SimpleNamespace(decision=lambda session_id: value({"status": "In Review"}))
    service.repo, service.client, service.clients = repo, client, {"primary": client}
    service.settings = SimpleNamespace(didit_environment="sandbox")
    service.limiter = SimpleNamespace(hit_rate_limit=lambda *a: value(True))
    logged = []
    monkeypatch.setattr("app.kyc.service.security_event", lambda name, **fields: logged.append(name))
    with pytest.raises(ApiError) as refused:
        asyncio.run(service.admin_refresh(ADMIN.user, ID, None))
    assert (refused.value.status, refused.value.reason, logged) == (403, "not_authorized", [])
