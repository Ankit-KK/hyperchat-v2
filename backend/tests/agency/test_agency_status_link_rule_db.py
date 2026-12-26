"""Which Partner Program status link works (app.agency.applications.STATUS_SQL), through the real worker and the real
route on the scratch database. A link ends when a newer email about its application was sent, or when the owner ran
email_delivery_restart(). Every scenario also runs with a changed condition and must then fail. Synthetic rows only."""

import asyncio
import re
from datetime import UTC, datetime, timedelta

import pytest

from app.agency import applications
from app.agency.applications import NOTICES, status_token
from app.core.config import Settings
from tests.agency.test_agency_applications_db import FORM
from tests.integration import ORIGIN, db, fixture_db, requires_db
from tests.test_email_delivery_db import (
    CHANNEL,
    NOT_ACCEPTED,
    UNCLEAR,
    Provider,
    application,
    decide,
    pass_time,
    receipt,
    run,
)

pytestmark = requires_db
WORKS, REFUSED = 200, 400


def secret() -> str:
    return Settings().auth_secret.get_secret_value()


class Site:
    def __init__(self, app) -> None:
        self.app = app

    def pass_(self, *script, **kw) -> list[str]:
        """One pass of the worker: the links in the emails it tried to send."""
        provider = Provider(*script)
        run(provider, hash_key=secret(), **kw)
        return [re.search(r"/partner-application\?token=(\S+)", m.text)[1] for m in provider.calls]

    def ask(self, token: str):
        with db() as conn:
            conn.execute("DELETE FROM public.rate_limits WHERE endpoint LIKE 'agency-application:%'")
        return self.app.post(FORM + "/status", json={"token": token}, headers=ORIGIN)

    def codes(self, *tokens: str) -> list[int]:
        return [self.ask(t).status_code for t in tokens]


@pytest.fixture
def site(app):
    """The delivery's start is put back afterwards: other tests write events from before now."""
    with fixture_db() as conn:
        start = conn.execute("SELECT start_at FROM public.email_delivery_state").fetchone()[0]
    yield Site(app)
    with fixture_db() as conn:
        conn.execute("UPDATE public.email_delivery_state SET start_at = %s", (start,))


def deliveries(aid: str) -> list[tuple]:
    with db() as conn:
        return conn.execute("SELECT id::text, state, as_of FROM public.email_deliveries WHERE subject_id = %s "
                            "ORDER BY as_of, id", (aid,)).fetchall()


def first_link(site) -> tuple[str, str]:
    aid = application()
    receipt()
    (link,) = site.pass_()
    assert deliveries(aid)[0][1] == "sent" and site.codes(link) == [WORKS]  # its own email ends no link
    return aid, link


# ── what does not end a link, and what does ──

def newer_email(end: str):
    """A newer email in every state but 'sent' leaves the older link alone; once one is sent, it ends."""
    def scenario(site) -> None:
        aid, old = first_link(site)
        receipt()
        if end == "waiting":
            site.pass_(active=False)
        elif end == "paused":  # the provider's channel is at fault: every email waits
            site.pass_(CHANNEL)
        elif end == "sending":
            with pytest.raises(asyncio.CancelledError):
                site.pass_("killed")
        elif end == "failed":
            site.pass_(NOT_ACCEPTED)
        elif end == "superseded":
            decide(aid, "rejected")
            site.pass_(NOT_ACCEPTED)
        elif end == "expired":
            with fixture_db() as conn:  # as if nothing could be sent for 8 days
                conn.execute("UPDATE public.email_deliveries SET as_of = as_of - interval '8 days'")
                conn.execute("UPDATE public.email_delivery_state SET start_at = start_at - interval '9 days'")
            site.pass_(active=False)
            old = status_token(secret(), aid, deliveries(aid)[0][2])
        elif end == "unknown":
            site.pass_(UNCLEAR)
            pass_time(aid, "24 hours")
            site.pass_()
        shown = {"paused": "waiting"}.get(end, end)
        assert shown in [d[1] for d in deliveries(aid)] and [d[1] for d in deliveries(aid)].count("sent") == 1
        assert site.codes(old) == [WORKS]
        pass_time(aid, "24 hours")
        site.pass_()  # ends or sends what is open
        receipt()
        site.pass_()
        assert [d[1] for d in deliveries(aid)].count("sent") >= 2 and site.codes(old) == [REFUSED]
    return scenario


def a_decision(site) -> None:
    aid, old = first_link(site)
    decide(aid, "rejected")
    seen = site.ask(old).json()  # until the decision's email went out: the status as it is now
    assert (seen["status"], seen["message"]) == ("rejected", NOTICES["rejected"])
    (new,) = site.pass_()
    assert site.codes(old, new) == [REFUSED, WORKS]
    seen = site.ask(new).json()
    assert set(seen) == {"status", "message", "applied_at", "decided_at"} and seen["status"] == "rejected"


def repeats(site) -> None:
    """A repeat of the current email, then of a newer one: the current link works until the newer one is accepted."""
    aid = application()
    receipt()
    (link,) = site.pass_(UNCLEAR)  # it may have arrived
    assert site.codes(link) == [WORKS]
    pass_time(aid, "1 minute")
    assert site.pass_() == [link] and site.codes(link) == [WORKS]  # the same email, the same link
    receipt()
    (newer,) = site.pass_(UNCLEAR)
    for wait in ("1 minute", "5 minutes"):
        assert site.codes(link) == [WORKS]
        pass_time(aid, wait)
        assert site.pass_(*[UNCLEAR] * (wait == "1 minute")) == [newer]
    assert site.codes(link, newer) == [REFUSED, WORKS]


def out_of_order(site) -> None:
    """The older email is accepted after the newer one: its link never works again, whatever follows."""
    aid = application()
    receipt()
    (older,) = site.pass_(UNCLEAR)
    decide(aid, "rejected")
    (newer,) = site.pass_()
    assert site.codes(older, newer) == [REFUSED, WORKS]
    with fixture_db() as conn:  # the answer to the older one arrives only now: accepted
        conn.execute("UPDATE public.email_deliveries SET state = 'sending', claimed_at = now() WHERE state = 'waiting'")
    with db() as conn:
        assert conn.execute("SELECT public.email_delivery_settle(id, tries, 'accepted', NULL, 'msg-2') "
                            "FROM public.email_deliveries WHERE state = 'sending'").fetchone()[0] == "sent"
    assert [d[1] for d in deliveries(aid)] == ["sent", "sent"] and site.codes(older, newer) == [REFUSED, WORKS]
    receipt()
    site.pass_(NOT_ACCEPTED)
    pass_time(aid, "8 days")
    site.pass_()
    assert site.codes(older, newer) == [REFUSED, WORKS]


def same_second(site) -> None:
    """Two emails of one second: the link carries the exact time, so the order is still definite."""
    aid = application()
    receipt()
    site.pass_(active=False)
    with fixture_db() as conn:
        conn.execute("UPDATE public.email_deliveries SET as_of = date_trunc('second', as_of)")
    (first,) = site.pass_()
    receipt()
    with fixture_db() as conn:
        conn.execute("UPDATE public.email_deliveries SET as_of = (SELECT min(as_of) FROM public.email_deliveries) "
                     "+ interval '1 microsecond' WHERE state = 'waiting'")
    (second,) = site.pass_()
    assert deliveries(aid)[1][2] - deliveries(aid)[0][2] == timedelta(microseconds=1)
    assert first != second and site.codes(first, second) == [REFUSED, WORKS]


def another_application(site) -> None:
    """The same address applies again: the newer application's email says nothing about the older one's link."""
    aid, _ = first_link(site)
    decide(aid, "rejected")
    (decided,) = site.pass_()
    second = application()
    receipt()
    (other,) = site.pass_()
    assert second != aid and [d[1] for d in deliveries(second)] == ["sent"]
    assert site.codes(decided, other) == [WORKS, WORKS]
    assert [site.ask(t).json()["status"] for t in (decided, other)] == ["rejected", "submitted"]


def after_the_restart(site) -> None:
    aid, old = first_link(site)
    receipt()
    (current,) = site.pass_()
    with fixture_db() as conn:  # the state of an older backup: the newer email was not recorded yet
        assert conn.execute("DELETE FROM public.email_deliveries WHERE id = %s", (deliveries(aid)[1][0],)).rowcount == 1
        conn.execute("SELECT public.email_delivery_restart()")
    assert site.codes(old, current) == [REFUSED, REFUSED]
    receipt()
    (new,) = site.pass_()
    assert site.codes(old, current, new) == [REFUSED, REFUSED, WORKS]


STATES = ("waiting", "paused", "sending", "failed", "superseded", "expired", "unknown")
SCENARIOS = {f"newer {s}": newer_email(s) for s in STATES} | {
    "a decision": a_decision, "repeats": repeats, "out of order": out_of_order, "same second": same_second,
    "another application": another_application, "after the restart": after_the_restart}
SENT, NEWER = "d.state = 'sent'", "d.as_of > %(as_of)s::timestamptz"
START, SAME = "%(as_of)s::timestamptz >= s.start_at", "d.subject_id = a.id"
CHANGES = [  # (the scenario that must notice, the condition, what it becomes)
    *((f"newer {s}", SENT, f"d.state IN ('sent', '{'waiting' if s == 'paused' else s}')") for s in STATES),
    ("repeats", SENT, "d.state IN ('sent', 'waiting')"),
    *((s, SENT, "false") for s in ("newer failed", "a decision", "repeats", "out of order", "same second")),
    ("repeats", NEWER, NEWER.replace(">", ">=")),
    ("out of order", NEWER, NEWER.replace(">", "<>")),
    ("same second", NEWER, NEWER + " + interval '1 second'"),
    ("another application", SAME, "true"),
    ("after the restart", START, "true"),
]


@pytest.mark.parametrize("name", SCENARIOS)
def test_the_rule(site, name):
    SCENARIOS[name](site)


@pytest.mark.parametrize(("name", "condition", "changed"), CHANGES)
def test_each_scenario_notices_a_changed_condition(site, monkeypatch, name, condition, changed):
    assert applications.STATUS_SQL.count(condition) == 1
    monkeypatch.setattr(applications, "STATUS_SQL", applications.STATUS_SQL.replace(condition, changed))
    with pytest.raises(AssertionError, match=r"\[(200|400)"):  # a link's answer, not a broken scenario
        SCENARIOS[name](site)


# ── what the rule rests on, and what it leaves as it was ──

def test_a_sent_email_stays_sent_whatever_runs_afterwards(site):
    aid, _ = first_link(site)

    def stored() -> str:
        with db() as conn:
            return conn.execute("SELECT to_jsonb(d)::text FROM public.email_deliveries d WHERE subject_id = %s",
                                (aid,)).fetchone()[0]
    before, did = stored(), deliveries(aid)[0][0]
    with db() as conn:  # every function the API and the worker may run
        for result in ("accepted", "refused", "channel", "unclear", "conflict"):
            assert conn.execute("SELECT public.email_delivery_settle(%s, 1, %s, 'x', NULL)",
                                (did, result)).fetchone()[0] == "stale"
        assert conn.execute("SELECT o_result FROM public.email_delivery_claim(%s, repeat('a', 64))",
                            (did,)).fetchone()[0] == "not_due"
        conn.execute("SELECT public.email_delivery_collect()")
    with fixture_db() as conn:  # and the owner's two
        conn.execute("SELECT public.email_delivery_finish(%s, 'failed', 'x')", (did,))
        conn.execute("SELECT public.email_delivery_restart()")
    assert stored() == before


def test_every_refused_link_gets_the_same_answer_and_30_days_stay_the_limit(site):
    aid, replaced = first_link(site)
    receipt()
    (current,) = site.pass_()
    now = datetime.now(UTC)
    with fixture_db() as conn:  # old enough that only the signed end can refuse the next one
        conn.execute("UPDATE public.email_delivery_state SET start_at = now() - interval '60 days'")
        conn.execute("DELETE FROM public.email_deliveries WHERE subject_id = %s", (aid,))
    assert site.codes(status_token(secret(), aid, now - timedelta(days=30, minutes=-1))) == [WORKS]
    expired = status_token(secret(), aid, now - timedelta(days=30, minutes=1))
    receipt()
    site.pass_()
    unknown = status_token(secret(), "00000000-0000-0000-0000-000000000000", now)
    answers = {(r.status_code, r.text) for r in map(site.ask, (replaced, current, expired, unknown, "no-token"))}
    assert len(answers) == 1 and answers.pop()[0] == REFUSED
