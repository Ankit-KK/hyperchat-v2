"""An administrator's decision on an application or an invitation that waited too long for another one, without a
database: the real services and repositories; only the connections are stand-ins.
On PostgreSQL: test_applications.py."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS

import psycopg
import pytest

from app.admin.applications import ApplicationRepository, ApplicationService
from app.admin.service import CHANGE_WAITED
from app.auth.service import AuthError, AuthService
from app.stepup.grants import Grant

ID = "11111111-1111-4111-8111-111111111111"
ADMIN = NS(id="a")
GRANT = Grant("g", "a", "s", "application.invite", f"application:{ID}", "h")
STOPPED = psycopg.errors.QueryCanceled("canceling statement due to statement timeout")


@asynccontextmanager
async def stopped_connection():
    """The database stops the first statement."""
    async def execute(*_):
        raise STOPPED

    @asynccontextmanager
    async def opened(**_):
        yield NS(execute=execute)
    yield NS(cursor=opened, transaction=opened)


async def _raise(*_):
    raise STOPPED


@pytest.fixture
def service():
    sent = []

    async def send(email):
        sent.append(email)

    async def alert(*_):
        pass
    settings = NS(invite_ttl_days=7, auth_link_url="https://x.invalid", auth_return_invite_links=False)
    s = ApplicationService(ApplicationRepository(stopped_connection, stopped_connection),
                           admin=NS(creator_fields=lambda body: {}, pusher_groups=(1,), creator_created_alert=alert),
                           auth=NS(settings=settings, sender=NS(send=send)))
    s.sent = sent
    return s


DECISIONS = {
    "approve": lambda s: s.approve(ADMIN, ID, {}, None),
    "reject": lambda s: s.reject(ADMIN, ID, "a reason", None, None),
    "reopen": lambda s: s.reopen(ADMIN, ID, None, None),
    "note": lambda s: s.note(ADMIN, ID, "a note", None)}
INVITES = {
    "invite": lambda s: s.invite(ADMIN, ID, None),
    "invite with an approval": lambda s: s.invite(ADMIN, ID, None, GRANT)}


def busy(call) -> None:
    with pytest.raises(AuthError) as refused:
        asyncio.run(call)
    assert (refused.value.status, refused.value.body()) == (503, {"error": CHANGE_WAITED, "code": "change_busy"})


@pytest.mark.parametrize("what", [*DECISIONS, *INVITES])
def test_a_decision_that_waited_too_long_says_that_nothing_happened(service, what):
    busy({**DECISIONS, **INVITES}[what](service))
    assert service.sent == []


@pytest.mark.parametrize("what", DECISIONS)
def test_a_decision_is_not_called_undone_when_only_the_read_after_it_was_stopped(service, what):
    async def saved(*_):
        return "ok", {"id": ID, "created_at": None}
    service.repo._run = saved
    with pytest.raises(psycopg.errors.QueryCanceled):
        asyncio.run(DECISIONS[what](service))


def test_an_invitation_without_an_application_that_waited_too_long_was_not_created(service):
    async def nobody(*_):
        return None
    auth = AuthService.__new__(AuthService)
    auth.repo, auth.settings, auth.sender = (NS(user_by_email=nobody, create_invite=_raise), service.auth.settings,
                                             service.auth.sender)
    busy(auth.create_invite(ADMIN, "new@example.invalid", "streamer", None))
    assert service.sent == []
