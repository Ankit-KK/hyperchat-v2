"""Migration 0112: the stored activation and Partner application emails (app.email_delivery) on the scratch database.
The provider is a fake that keeps Resend's documented promise: one message per idempotency key, and a key used with
another message is refused. Time passes by moving the stored times back. Synthetic rows only."""

import asyncio
import logging
import threading
from dataclasses import replace
from datetime import UTC
from pathlib import Path

import psycopg
import pytest

from app.agency.applications import NOTICES
from app.auth.email import EmailDeliveryError, EmailRecipientNotAllowed, render
from app.cli import connection_factory
from app.core.config import Settings
from app.email_delivery import EmailDeliverer
from app.worker import build_email_deliverer
from tests.integration import DOMAIN, db, fixture_db, make_streamer, make_user, requires_db, signed_in, update_streamer

pytestmark = requires_db
REFUSED = psycopg.errors.InsufficientPrivilege
CHANNEL = EmailDeliveryError("refused_auth", "channel", "http_401")
UNCLEAR = EmailDeliveryError("transient", "unclear", "no_answer")
NOT_ACCEPTED = EmailDeliveryError("rejected", "refused", "http_422")


class Provider:
    """`accepted` is what reached a mailbox. Each entry of `script` is used for one call: None accepts, "lost" accepts
    and loses the answer, "killed" accepts and stops the worker, an exception is raised without accepting."""

    def __init__(self, *script) -> None:
        self.script, self.calls, self.accepted, self.keys = list(script), [], [], {}

    async def send(self, email) -> str:
        self.calls.append(email)
        step = self.script.pop(0) if self.script else None
        if isinstance(step, BaseException):
            raise step
        message = (email.to, email.text, email.html)
        if self.keys.setdefault(email.idempotency_key, message) != message:
            raise EmailDeliveryError("rejected", "conflict", "http_409")
        if message not in self.accepted:
            self.accepted.append(message)
        if step == "killed":
            raise asyncio.CancelledError
        if step == "lost":
            raise UNCLEAR
        return "msg-1"


class EarlierRelease(EmailDeliverer):
    """The worker before 11.17: a status email has no status link. Its exact text is pinned in
    tests/agency/test_agency_application_status.py."""

    def _message(self, row):
        email = render("agency-application-status", row["address"], self.public_url,
                       idempotency_key=f"email-delivery-{row['id']}", Status=NOTICES[row["status_shown"]],
                       AsOf=row["as_of"].astimezone(UTC).strftime("%d %B %Y, %H:%M:%S UTC"))
        return replace(email, html=email.html.replace("Check your application", "Visit HyperChat")
                       .replace("The link works for 30 days, or until our next email about your application. ", ""),
                       text=email.text.replace(
                           "Check your application (this link works for 30 days, or until our next email about it):", "HyperChat:"))


def deliverer(provider, *, active: bool = True, hash_key: str = "k" * 32, release=EmailDeliverer) -> EmailDeliverer:
    return release(connection_factory(Settings()), provider, active=active, hash_key=hash_key,
                   dashboard_url="https://app.example.invalid", auth_url="https://auth.example.invalid",
                   public_url="https://example.invalid")


def run(provider, **kw) -> list[tuple[str, str]]:
    return asyncio.run(deliverer(provider, **kw).run_once())


def activated(name: str = "mail", *, ago: str = "0") -> tuple[str, str]:
    """An active creator with the event row every activation writes: (creator id, owner's address)."""
    owner = f"{name}{DOMAIN}"
    cid = make_streamer(f"authtest-{name}", make_user(owner))
    event(cid, ago=ago)
    return cid, owner


def event(cid: str, action: str = "activate", ago: str = "0") -> None:
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.creator_status_events (streamer_id, action, from_status, to_status, created_at) "
                     "VALUES (%s, %s, 'pending', 'active', now() - %s::interval)", (cid, action, ago))


def application(name: str = "partner", status: str = "submitted") -> str:
    with fixture_db() as conn:
        aid = conn.execute(
            "INSERT INTO public.agency_applications (organization_name, organization_type, country_code, "
            "representative_name, contact_email, description, terms_version, terms_sha256) VALUES ('Northwind', "
            "'agency', 'IN', 'Asha Rao', %s, 'd', 't1', repeat('a', 64)) RETURNING id::text", (name + DOMAIN,)).fetchone()[0]
    if status != "submitted":
        decide(aid, status)
    return aid


def decide(aid: str, status: str) -> None:
    with db() as conn:
        admin = conn.execute("SELECT id::text FROM public.users WHERE email = %s", ("mail-boss" + DOMAIN,)).fetchone()
        admin = admin[0] if admin else make_user("mail-boss" + DOMAIN, role="admin")
        assert conn.execute("SELECT public.agency_application_reject(%s, %s, 'internal note')" if status == "rejected" else
                            "SELECT o_result FROM public.agency_application_approve(%s, %s)", (aid, admin)
                            ).fetchone()[0] == status


def receipt(name: str = "partner") -> None:
    with db() as conn:
        conn.execute("SELECT public.email_delivery_request_receipt(%s)", (name + DOMAIN,))


def rows(subject: str) -> list[tuple]:
    with db() as conn:
        return conn.execute("SELECT kind, status_shown, state, tries, reason FROM public.email_deliveries "
                            "WHERE subject_id = %s ORDER BY created_at, id", (subject,)).fetchall()


def state(subject: str) -> tuple:
    (row,) = rows(subject)
    return row[2:]


def pass_time(subject: str, interval: str) -> None:
    """The row and the channel's wait, as if `interval` had passed."""
    with fixture_db() as conn:
        conn.execute("UPDATE public.email_deliveries SET next_try_at = next_try_at - %(i)s::interval, claimed_at = "
                     "claimed_at - %(i)s::interval, first_unclear_at = first_unclear_at - %(i)s::interval "
                     "WHERE subject_id = %(s)s", {"i": interval, "s": subject})
        conn.execute("UPDATE public.email_delivery_state SET channel_next_try_at = channel_next_try_at - %s::interval",
                     (interval,))


@pytest.fixture(autouse=True)
def clean(env):
    yield


# ── one email per activation and per decision ──

def test_an_activation_sends_one_email_to_the_owner_and_never_a_second():
    cid, owner = activated()
    provider = Provider()
    assert [r for _, r in run(provider)] == ["sent"]
    (mail,) = provider.accepted
    assert mail[0] == owner and mail[1].split("\n")[3] == "https://app.example.invalid/"
    event(cid, "suspend")
    event(cid, "reactivate")  # a reinstated creator is not told again
    event(cid)  # nor by a second event of the same kind
    assert run(provider) == [] and len(provider.calls) == 1
    assert rows(cid) == [("creator_activated", "active", "sent", 1, None)]


def test_an_activation_or_decision_from_before_the_start_sends_nothing():
    cid, _ = activated()
    aid = application(status="rejected")
    with fixture_db() as conn:
        before = conn.execute("SELECT start_at FROM public.email_delivery_state").fetchone()[0]
        conn.execute("UPDATE public.email_delivery_state SET start_at = clock_timestamp()")
    try:
        assert run(Provider()) == [] and rows(cid) == rows(aid) == []
    finally:
        with fixture_db() as conn:
            conn.execute("UPDATE public.email_delivery_state SET start_at = %s", (before,))


def test_an_event_that_commits_late_is_still_found():
    """The collector keeps no position: an older event that appears after a newer one was sent gets its email."""
    late_owner = make_user("late" + DOMAIN)
    late = make_streamer("authtest-late", late_owner)
    activated("early")
    run(Provider())
    event(late, ago="1 minute")
    with fixture_db() as conn:
        start = conn.execute("SELECT start_at FROM public.email_delivery_state").fetchone()[0]
        conn.execute("UPDATE public.email_delivery_state SET start_at = now() - interval '1 hour'")
    try:
        assert [r for _, r in run(Provider())] == ["sent"] and state(late)[0] == "sent"
    finally:
        with fixture_db() as conn:
            conn.execute("UPDATE public.email_delivery_state SET start_at = %s", (start,))


def test_each_decision_sends_one_email_without_the_note_or_the_organisation():
    aid = application(status="rejected")
    provider = Provider()
    run(provider)
    run(provider)
    ((to, text, html),) = provider.accepted
    assert to == "partner" + DOMAIN and "can't accept it" in text
    assert not [p for p in ("internal note", "Northwind", "Asha") if p in text + html]
    assert rows(aid) == [("application_decided", "rejected", "sent", 1, None)]


def test_a_decision_replaces_a_waiting_receipt_and_a_new_application_replaces_an_old_decision():
    aid = application()
    receipt()
    receipt()  # a second form while the first receipt waits adds nothing
    assert len(rows(aid)) == 1
    decide(aid, "rejected")
    provider = Provider()
    run(provider)
    assert [r[:3] for r in rows(aid)] == [("application_received", "submitted", "superseded"),
                                          ("application_decided", "rejected", "sent")]
    assert len(provider.calls) == 1
    old = application("again", "rejected")
    application("again")  # applied again before the decision's email went out
    run(provider)
    assert state(old) == ("superseded", 0, "no_longer_true") and len(provider.calls) == 1


def test_a_receipt_tells_the_address_its_current_status():
    aid = application(status="rejected")
    provider = Provider()
    run(provider)
    receipt()
    run(provider)
    assert [r[:3] for r in rows(aid)] == [("application_decided", "rejected", "sent"),
                                          ("application_received", "rejected", "sent")]
    receipt("nobody")  # no application: nothing is stored
    assert run(provider) == []


# ── independent of email ──

def test_a_locked_or_missing_email_table_stops_neither_an_activation_nor_a_decision():
    aid = application()
    with fixture_db() as conn, conn.transaction():
        conn.execute("LOCK TABLE public.email_deliveries, public.email_delivery_state IN ACCESS EXCLUSIVE MODE")
        cid, _ = activated()
        decide(aid, "rejected")  # both committed while the lock is held
    assert sorted(r for _, r in run(Provider())) == ["sent", "sent"]
    assert state(cid)[0] == state(aid)[0] == "sent"


@pytest.mark.parametrize("change", ["suspended", "no owner", "owner inactive"])
def test_an_activation_that_is_no_longer_true_is_not_sent(change):
    cid, owner = activated()
    if change == "owner inactive":
        with fixture_db() as conn:
            conn.execute("UPDATE public.users SET is_active = false WHERE email = %s", (owner,))
    else:
        update_streamer(cid, **({"status": "suspended"} if change == "suspended" else {"user_id": None}))
    provider = Provider()
    run(provider)
    assert provider.calls == [] and state(cid) == ("superseded", 0, "no_longer_true")


# ── every result ends in one state ──

@pytest.mark.parametrize(("answer", "expected"), [
    (NOT_ACCEPTED, ("failed", 1, "http_422")),
    (EmailRecipientNotAllowed(), ("failed", 1, "recipient_not_allowed")),
    (EmailDeliveryError("rejected", "conflict", "http_409"), ("unknown", 1, "http_409")),
    (UNCLEAR, ("waiting", 1, "no_answer")),
    (RuntimeError("the provider's words"), ("waiting", 1, "send_error")),
    (CHANNEL, ("waiting", 1, "http_401")),
])
def test_one_answer(answer, expected):
    cid, _ = activated()
    run(Provider(answer))
    assert state(cid) == expected


def test_an_unclear_try_repeats_with_the_same_key_and_text_at_growing_waits():
    cid, _ = activated()
    provider = Provider(*[UNCLEAR] * 5)
    run(provider)
    for wait, early in (("1 minute", "50 seconds"), ("5 minutes", "4 minutes"), ("30 minutes", "29 minutes"),
                        ("2 hours", "110 minutes"), ("6 hours", "5 hours")):
        pass_time(cid, early)
        assert run(provider) == []
        pass_time(cid, wait)
        assert len(run(provider)) == 1
    assert state(cid)[:2] == ("sent", 6) and len(provider.accepted) == 1
    assert len({(m.idempotency_key, m.text, m.to) for m in provider.calls}) == 1


@pytest.mark.parametrize("crash", ["killed", "lost"])
def test_a_message_accepted_but_not_recorded_is_never_delivered_twice(crash):
    cid, _ = activated()
    provider = Provider(crash)
    if crash == "killed":
        with pytest.raises(asyncio.CancelledError):
            run(provider)
        assert state(cid)[0] == "sending" and run(provider) == []  # another worker does not take it yet
        pass_time(cid, "11 minutes")
    else:
        run(provider)
        pass_time(cid, "1 minute")
    run(provider)
    assert len(provider.calls) == 2 and len(provider.accepted) == 1 and state(cid)[0] == "sent"


@pytest.mark.parametrize("crash", ["killed", "lost"])
def test_after_23_hours_an_unclear_email_is_unknown_and_never_tried_again(crash):
    cid, _ = activated()
    provider = Provider(crash)
    if crash == "killed":
        with pytest.raises(asyncio.CancelledError):
            run(provider)
    else:
        run(provider)
    pass_time(cid, "23 hours")
    assert run(provider) == [] and len(provider.calls) == 1
    assert state(cid) == ("unknown", 1, "key_window_over")


@pytest.mark.parametrize(("first", "expected"), [(UNCLEAR, "unknown"), (CHANNEL, "failed")])
def test_another_address_after_a_first_try_is_not_tried(first, expected):
    cid, owner = activated()
    provider = Provider(first)
    run(provider)
    with fixture_db() as conn:
        conn.execute("UPDATE public.users SET email = %s WHERE email = %s", ("moved" + DOMAIN, owner))
    pass_time(cid, "1 minute")
    run(provider)
    assert len(provider.calls) == 1 and state(cid) == (expected, 1, "message_changed")


@pytest.mark.parametrize("first", [UNCLEAR, CHANNEL, "lost", "killed"], ids=["unclear", "channel", "lost", "killed"])
def test_a_status_email_first_tried_by_the_release_before_11_17_is_still_sent_once(first):
    aid = application()
    receipt()
    provider = Provider(first)
    if first == "killed":
        with pytest.raises(asyncio.CancelledError):
            run(provider, release=EarlierRelease)
    else:
        run(provider, release=EarlierRelease)
    pass_time(aid, "11 minutes")
    run(provider)
    assert state(aid) == ("sent", 2, None) and len(provider.accepted) == 1
    assert provider.calls[0] == provider.calls[1] and "token=" not in provider.calls[1].text


def ends_after_a_change() -> list[str]:
    """The check of deploy/README.md: the emails that a changed message would end."""
    text = (Path(__file__).resolve().parents[2] / "deploy/README.md").read_text(encoding="utf-8")
    query = text.split("### Stored emails before a switch", 1)[1].split("```sql\n", 1)[1].split("```", 1)[0]
    with db() as conn:
        return [str(r[0]) for r in conn.execute(query).fetchall()]


@pytest.mark.parametrize(("first", "expected"), [(UNCLEAR, "unknown"), (CHANNEL, "failed")], ids=["unclear", "channel"])
@pytest.mark.parametrize("change", ["address", "secret"])
def test_a_status_email_whose_message_really_changed_is_still_not_sent(first, expected, change):
    aid = application()
    receipt()
    assert ends_after_a_change() == []  # not tried yet
    provider = Provider(first)
    run(provider, release=EarlierRelease)
    assert len(ends_after_a_change()) == 1
    if change == "address":
        with fixture_db() as conn:
            conn.execute("UPDATE public.agency_applications SET contact_email = %s WHERE id = %s",
                         ("moved" + DOMAIN, aid))
    pass_time(aid, "1 minute")
    run(provider, hash_key="x" * 32 if change == "secret" else "k" * 32)
    assert len(provider.calls) == 1 and state(aid) == (expected, 1, "message_changed") and ends_after_a_change() == []


def test_without_a_key_for_the_hash_there_is_one_try_only():
    cid, _ = activated()
    provider = Provider(UNCLEAR)
    run(provider, hash_key="")
    pass_time(cid, "1 minute")
    run(provider, hash_key="")
    assert len(provider.calls) == 1 and state(cid)[0] == "unknown"


def test_a_refusal_after_an_unclear_try_is_unknown_not_failed():
    cid, _ = activated()
    provider = Provider(UNCLEAR, NOT_ACCEPTED)
    run(provider)
    pass_time(cid, "1 minute")
    run(provider)
    assert state(cid) == ("unknown", 2, "http_422")


def test_a_channel_fault_pauses_everyone_then_one_is_tried_and_success_frees_the_rest():
    ids = [activated(f"ch{i}")[0] for i in range(3)]
    provider = Provider(CHANNEL, CHANNEL)
    assert [r for _, r in run(provider)] == ["waiting", "paused"]
    assert run(provider) == [(_first_waiting(), "paused")] and len(provider.calls) == 1
    for cid in ids:  # past the first wait: one try, the second fault waits 5 minutes
        pass_time(cid, "1 minute")
    assert [r for _, r in run(provider)] == ["waiting", "paused"] and len(provider.calls) == 2
    with db() as conn:
        failures, wait = conn.execute("SELECT channel_failures, channel_next_try_at - now() FROM "
                                      "public.email_delivery_state").fetchone()
    assert failures == 2 and 240 < wait.total_seconds() <= 300
    for cid in ids:
        pass_time(cid, "5 minutes")
    assert [r for _, r in run(provider)] == ["sent"] * 3 and len(provider.accepted) == 3


def _first_waiting() -> str:
    with db() as conn:
        return conn.execute("SELECT id::text FROM public.email_deliveries WHERE state = 'waiting' AND next_try_at <= now() "
                            "ORDER BY next_try_at, id LIMIT 1").fetchone()[0]


# ── email off ──

def test_while_email_is_off_nothing_is_called_or_marked_sent_and_after_7_days_it_expires():
    cid, _ = activated()
    provider = Provider()
    assert run(provider, active=False) == [] and state(cid) == ("waiting", 0, None)
    with fixture_db() as conn:
        conn.execute("UPDATE public.email_deliveries SET as_of = now() - interval '7 days' WHERE subject_id = %s", (cid,))
    run(provider, active=False)
    assert provider.calls == [] and state(cid) == ("expired", 0, "too_old")
    assert run(provider) == []  # switched on: no old message goes out


def test_the_worker_sends_only_with_an_active_onboarding_category():
    factory = connection_factory(Settings())
    assert build_email_deliverer(Settings(), factory).active is False  # disabled backend
    assert build_email_deliverer(Settings(email_backend="resend"), factory).active is False  # no active category
    on = Settings(email_backend="resend", email_active_categories="onboarding",
                  email_onboarding_from="HyperChat <no-reply@onboarding.quicktestspace.site>",
                  email_onboarding_resend_api_key="re_TEST_onboarding_key_1",
                  email_onboarding_verified_domain="onboarding.quicktestspace.site")
    assert build_email_deliverer(on, factory).active is True


# ── two workers, roles, logs, restore ──

def test_two_workers_send_one_email():
    cid, _ = activated()
    provider, barrier = Provider(), threading.Barrier(2)

    def work():
        barrier.wait()
        run(provider)

    threads = [threading.Thread(target=work) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(provider.calls) == 1 and state(cid)[:2] == ("sent", 1)


@pytest.mark.parametrize(("limit", "column"), [("7 days", "as_of"), ("23 hours", "first_unclear_at")])
def test_a_claim_that_is_still_open_when_the_limit_passes_is_not_ended_by_another_worker(limit, column):
    """The claim starts just before the limit, the other worker's collect just after it."""
    cid, _ = activated()

    def collect():
        with db() as conn:
            conn.execute("SELECT public.email_delivery_collect()")

    if column == "first_unclear_at":
        run(Provider(UNCLEAR))
    else:
        collect()
    with fixture_db() as conn:
        conn.execute(f"UPDATE public.email_deliveries SET next_try_at = now(), {column} = "
                     "clock_timestamp() - %s::interval + interval '2 seconds' WHERE subject_id = %s", (limit, cid))
    other = threading.Thread(target=collect)
    with db() as conn, conn.transaction():
        did, tries = conn.execute("SELECT id, tries FROM public.email_deliveries WHERE subject_id = %s", (cid,)).fetchone()
        assert conn.execute("SELECT o_result FROM public.email_delivery_claim(%s, COALESCE((SELECT message_hash FROM "
                            "public.email_deliveries WHERE id = %s), repeat('a', 64)))", (did, did)).fetchone()[0] == "claimed"
        conn.execute("SELECT pg_sleep(2.5)")
        other.start()
        other.join(1)  # without the lock's second look it waits here and then ends the claimed row
    other.join()
    with db() as conn:
        assert conn.execute("SELECT public.email_delivery_settle(%s, %s, 'accepted', NULL, 'msg-1')",
                            (did, tries + 1)).fetchone()[0] == "sent"
    assert state(cid)[:2] == ("sent", tries + 1)


def _claimed(cid: str, age: str) -> tuple[str, int]:
    """A row in `sending` whose claim and event are `age` old: (id, the try)."""
    with db() as conn:
        conn.execute("SELECT public.email_delivery_collect()")
        did = conn.execute("SELECT id FROM public.email_deliveries WHERE subject_id = %s", (cid,)).fetchone()[0]
        result, tries = conn.execute("SELECT * FROM public.email_delivery_claim(%s, repeat('a', 64))", (did,)).fetchone()
    assert result == "claimed"
    with fixture_db() as conn:
        conn.execute("UPDATE public.email_deliveries SET claimed_at = claimed_at - %(a)s::interval, "
                     "as_of = as_of - %(a)s::interval WHERE id = %(i)s", {"a": age, "i": did})
    return did, tries


@pytest.mark.parametrize("other", ["email_delivery_collect", "email_delivery_restart"])
def test_a_confirmed_delivery_is_never_overwritten_while_its_answer_is_being_stored(other):
    """The answer is stored but not committed. The other worker (its lease check and expiry) or the owner's restart
    still sees `sending`, waits for the row, and must leave `sent` alone."""
    cid, _ = activated()
    did, tries = _claimed(cid, "8 days")

    def run_other():
        with (db() if other == "email_delivery_collect" else fixture_db()) as conn:
            conn.execute(f"SELECT public.{other}()")

    thread = threading.Thread(target=run_other)
    with db() as conn, conn.transaction():
        assert conn.execute("SELECT public.email_delivery_settle(%s, %s, 'accepted', NULL, 'msg-1')",
                            (did, tries)).fetchone()[0] == "sent"
        thread.start()
        thread.join(1)
        assert thread.is_alive()  # it does wait for the row
    thread.join()
    run_other()  # and once more, afterwards
    assert state(cid) == ("sent", 1, None)


def test_two_workers_expiring_the_same_emails_end_each_one_once():
    """One worker's expiry is open while the other's starts and finishes; then both at the same moment."""
    cids = [activated(f"expire{n}")[0] for n in range(4)]

    def row(cid):
        with db() as conn:
            return conn.execute("SELECT to_jsonb(d) FROM public.email_deliveries d WHERE subject_id = %s", (cid,)).fetchone()[0]

    def due(some):
        with fixture_db() as conn:
            conn.execute("UPDATE public.email_deliveries SET as_of = now() - interval '8 days' WHERE subject_id = ANY(%s)",
                         (some,))

    def collect():
        with db() as conn:
            conn.execute("SELECT public.email_delivery_collect()")

    collect()
    due(cids[:2])
    with db() as first, first.transaction():
        first.execute("SELECT public.email_delivery_collect()")
        ended = first.execute("SELECT jsonb_agg(to_jsonb(d) ORDER BY d.id) FROM public.email_deliveries d "
                              "WHERE subject_id = ANY(%s)", (cids[:2],)).fetchone()[0]
        second = threading.Thread(target=collect)
        second.start()
        second.join(10)
        assert not second.is_alive()  # it skips what the first one holds
    collect()
    assert sorted((row(c) for c in cids[:2]), key=lambda r: r["id"]) == sorted(ended, key=lambda r: r["id"])
    assert [state(c)[0] for c in cids] == ["expired", "expired", "waiting", "waiting"]
    due(cids[2:])
    both = [threading.Thread(target=collect) for _ in range(2)]
    for t in both:
        t.start()
    for t in both:
        t.join()
    assert [state(c)[0] for c in cids] == ["expired"] * 4


def test_the_lease_passes_to_one_worker_and_the_old_owner_can_no_longer_end_the_email():
    cid, _ = activated()
    did, old = _claimed(cid, "11 minutes")
    barrier, results = threading.Barrier(2), []

    def take_over():
        with db() as conn:
            barrier.wait()
            conn.execute("SELECT public.email_delivery_collect()")
            results.append(conn.execute("SELECT o_result, o_try FROM public.email_delivery_claim(%s, repeat('a', 64))",
                                        (did,)).fetchone())

    threads = [threading.Thread(target=take_over) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results, key=str) == [("claimed", old + 1), ("not_due", None)]
    with db() as conn:
        for answer in (("refused", "http_422", None), ("unclear", "no_answer", None), ("conflict", "http_409", None)):
            assert conn.execute("SELECT public.email_delivery_settle(%s, %s, %s, %s, %s)",
                                (did, old, *answer)).fetchone()[0] == "stale"
        assert conn.execute("SELECT public.email_delivery_settle(%s, %s, 'accepted', NULL, 'msg-1')",
                            (did, old + 1)).fetchone()[0] == "sent"
        assert conn.execute("SELECT public.email_delivery_settle(%s, %s, 'refused', 'http_422', NULL)",
                            (did, old)).fetchone()[0] == "stale"
    assert state(cid)[:2] == ("sent", old + 1)


def test_an_answer_to_a_try_that_was_taken_over_changes_nothing():
    cid, _ = activated()
    with pytest.raises(asyncio.CancelledError):
        run(Provider("killed"))
    pass_time(cid, "11 minutes")
    run(Provider(UNCLEAR))  # the second try
    with db() as conn:
        assert conn.execute("SELECT public.email_delivery_settle(id, 1, 'refused', 'http_422', NULL) FROM "
                            "public.email_deliveries WHERE subject_id = %s", (cid,)).fetchone()[0] == "stale"
    assert state(cid) == ("waiting", 2, "no_answer")


@pytest.mark.parametrize("role", ["hyperchat_app", "hyperchat_worker", "hyperchat_readonly", "hyperchat_lifecycle"])
def test_no_runtime_role_writes_a_delivery_or_restarts(role):
    activated()
    with db() as conn:
        conn.execute("SELECT public.email_delivery_collect()")
    with db(role) as conn:
        conn.execute("SET default_transaction_read_only = off")  # the missing right refuses, not readonly's default
        for sql in ("UPDATE public.email_deliveries SET state = 'waiting'", "DELETE FROM public.email_deliveries",
                    "INSERT INTO public.email_deliveries (kind, subject_id, status_shown, as_of) VALUES "
                    "('application_received', gen_random_uuid(), 'submitted', now())",
                    "UPDATE public.email_delivery_state SET start_at = now()", "SELECT public.email_delivery_restart()",
                    "SELECT public.email_delivery_finish(gen_random_uuid(), 'sent', NULL)"):
            with pytest.raises(REFUSED):
                conn.execute(sql)
        if role != "hyperchat_app":
            with pytest.raises(REFUSED):
                conn.execute("SELECT public.email_delivery_collect()")


def test_no_address_or_text_is_stored_or_logged(caplog):
    caplog.set_level(logging.DEBUG)
    cid, owner = activated("markedperson")
    aid = application("markedpartner", "rejected")
    run(Provider(RuntimeError(f"cannot send to {owner}"), NOT_ACCEPTED))
    with db() as conn:
        stored = str(conn.execute("SELECT row_to_json(d)::text FROM public.email_deliveries d").fetchall())
    logged = "\n".join(r.getMessage() + str(r.__dict__) for r in caplog.records if r.name.startswith("hyperchat"))
    assert cid in stored and aid in stored and "email delivery" in logged
    for private in ("markedperson", "markedpartner", DOMAIN, "can't accept it", "page is now live", "Northwind"):
        assert private not in stored and private not in logged


def test_after_a_restore_the_owners_function_ends_what_is_open_and_starts_anew():
    waiting, _ = activated("open")
    run(Provider(), active=False)
    missed, _ = activated("missed")  # an event nobody collected before the restore
    with fixture_db() as conn:
        start = conn.execute("SELECT start_at FROM public.email_delivery_state").fetchone()[0]
        assert conn.execute("SELECT public.email_delivery_restart()").fetchone()[0] == 1
    try:
        provider = Provider()
        assert run(provider) == [] and provider.calls == []
        assert state(waiting) == ("unknown", 0, "restarted") and rows(missed) == []
        later, _ = activated("later")
        assert [r for _, r in run(provider)] == ["sent"] and state(later)[0] == "sent"
    finally:
        with fixture_db() as conn:
            conn.execute("UPDATE public.email_delivery_state SET start_at = %s", (start,))


# ── the administrators' list ──

def test_administrators_see_what_was_not_delivered_and_never_an_address(app):
    url = "/api/v1/admin/email-deliveries"
    assert app.get(url).status_code == 401
    failed, owner = activated("listed")
    run(Provider(NOT_ACCEPTED))
    headers = signed_in(app, "mail-admin" + DOMAIN, role="admin")
    r = app.get(url, params={"state": "failed"}, headers=headers)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["attention"] == {"failed": 1, "expired": 0, "unknown": 0} and body["total"] == 1
    (item,) = body["deliveries"]
    assert (item["kind"], item["subject_id"], item["slug"], item["state"], item["reason"]) == (
        "creator_activated", failed, "authtest-listed", "failed", "http_422")
    assert owner not in r.text and "message" not in item
    assert app.get(url, params={"state": "sent"}, headers=headers).json()["deliveries"] == []
    assert app.get(url, params={"state": "nonsense"}, headers=headers).status_code in (400, 422)
