"""0140 on PostgreSQL: an approval, its passkey and its session stay valid until the protected
action is finished. Expiry by the real clock, both orders of every withdrawal against stepup_consume and against the record
of an action without an approval, no substitute session or passkey, and administrators who change each other.

"Waits" is always seen in pg_blocking_pids, never assumed from a pause."""

import asyncio
import dataclasses
import threading
import time
import uuid
from contextlib import contextmanager
from types import SimpleNamespace as NS

import psycopg
import pytest

from app.admin.repository import LastAdminError
from app.admin.service import CHANGE_WAITED, SESSIONS_WAITED
from app.auth.service import SIGN_OUT_WAITED
from app.auth.tokens import sha256_hex
from app.cli import connection_factory
from app.core.config import Settings
from app.dashboard.repository import DashboardRepository
from app.stepup import canonical
from app.stepup.actions import StepUp
from app.stepup.grants import Grant, StepUpRefused
from tests.admin.test_account_history_db import repositories
from tests.integration import (
    DOMAIN,
    acting_admin,
    csrf_headers,
    db,
    fixture_db,
    login,
    make_admin,
    make_streamer,
    make_user,
    requires_db,
)
from tests.security.test_request_limits_db import accept
from tests.stepup.test_stepup_db import (  # noqa: F401 (verifier: the fixture)
    ACTIVATE,
    CONSUME,
    REFUSED,
    RP,
    admin_session,
    approve,
    enrolled,
    grant,
    guards_off,
    refusal,
    register,
    run,
    verifier,
)
from tests.stepup.test_stepup_enforcement_db import signup

pytestmark = [requires_db, pytest.mark.usefixtures("env")]
STRICTER = (psycopg.IsolationLevel.REPEATABLE_READ, psycopg.IsolationLevel.SERIALIZABLE)
RECORD = "SELECT public.admin_account_record('sessions_ended', %s, %s, %s, NULL, NULL, NULL, NULL, NULL, NULL, 1)"


class Approved:
    """An administrator with one unspent approval, and with a second live session and a second active passkey, which must
    never stand in for the approval's own."""

    def __init__(self, v, name: str) -> None:
        self.email = name + DOMAIN
        self.uid, self.sid, self.auth = enrolled(v, name)
        with fixture_db() as conn:
            self.passkey, self.fingerprint = conn.execute(
                "SELECT id::text, fingerprint FROM public.webauthn_credentials WHERE user_id = %s", (self.uid,)).fetchone()
        self.grant = grant(v, self.uid, self.sid, self.auth)
        assert approve(self.email, register(v, self.uid, self.sid)[1]) == "ok"
        admin_session(self.uid)

    def spend(self, conn) -> str:
        g = self.grant
        return conn.execute(CONSUME, (g["grant_id"], self.uid, self.sid, g["action"], g["target"],
                                      g["params_hash"])).fetchone()[0]

    def unspent(self) -> bool:
        with fixture_db() as conn:
            return conn.execute("SELECT consumed_at IS NULL AND claimed_at IS NULL FROM public.stepup_grants WHERE id = %s",
                                (self.grant["grant_id"],)).fetchone()[0]


@pytest.fixture
def boss(verifier):  # noqa: F811
    return Approved(verifier, "al-boss")


def withdraw(conn, how: str, who) -> None:
    """The real statements that end what an approval rests on; `who` has uid, sid, email and fingerprint."""
    sql, args = {
        "sign out": ("UPDATE public.sessions SET revoked_at = now() WHERE id = %s", (who.sid,)),
        "switch off": ("UPDATE public.users SET is_active = false WHERE id = %s", (who.uid,)),
        "remove the role": ("UPDATE public.users SET role = 'streamer' WHERE id = %s", (who.uid,)),
        "withdraw the passkey": ("SELECT public.stepup_revoke_credential(%s, %s, 'test-operator', 'lost')",
                                 (who.email, who.fingerprint)),
        "recover": ("SELECT public.stepup_recover_admin(%s, 'test-operator', 'lost')", (who.email,)),
    }[how]
    conn.execute(sql, args)


WITHDRAWALS = {"sign out": "session_invalid", "switch off": "not_admin", "remove the role": "not_admin",
               "withdraw the passkey": "credential_revoked", "recover": "credential_revoked"}


def until_waiting(holder, n: int = 1) -> None:
    """Until n connections wait, directly or behind one another, for the transaction `holder` has open."""
    deadline = time.monotonic() + 15
    with fixture_db() as conn:
        while time.monotonic() < deadline:
            waiting = dict(conn.execute("SELECT pid, pg_blocking_pids(pid) FROM pg_stat_activity WHERE datname = "
                                        "current_database() AND cardinality(pg_blocking_pids(pid)) > 0").fetchall())
            behind = {holder.info.backend_pid}
            for _ in waiting:
                behind |= {pid for pid, blockers in waiting.items() if behind & set(blockers)}
            if len(behind) > n:
                return
            time.sleep(0.02)
    raise AssertionError("it never waited")


class Later:
    """`work` on a thread; result() returns or raises what it did."""

    def __init__(self, work) -> None:
        self.got, self.error = None, None

        def go():
            try:
                self.got = work()
            except Exception as exc:  # noqa: BLE001 (raised again by result)
                self.error = exc
        self.thread = threading.Thread(target=go, daemon=True)
        self.thread.start()

    def result(self):
        self.thread.join(30)
        assert not self.thread.is_alive()
        if self.error is not None:
            raise self.error
        return self.got


@contextmanager
def open_transaction(conn):
    """Left open for the caller to end; rolled back otherwise."""
    conn.execute("BEGIN")
    try:
        yield conn
    finally:
        if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
            conn.execute("ROLLBACK")


# ── expiry by the real clock ────────────────────────────────────────────────────────────────────────────────────────

EXPIRING = {"approval": ("stepup_grants", "expires_at", "expired"),
            "idle": ("sessions", "idle_expires_at", "session_invalid"),
            "absolute": ("sessions", "absolute_expires_at", "session_invalid")}


def expires_in(seconds: float, what: str, who: Approved) -> None:
    table, column, _ = EXPIRING[what]
    row = who.grant["grant_id"] if table == "stepup_grants" else who.sid
    with guards_off("stepup_grants") as conn:
        assert conn.execute(f"UPDATE public.{table} SET {column} = clock_timestamp() + make_interval(secs => %s) WHERE id = %s",
                            (seconds, row)).rowcount == 1


@pytest.mark.parametrize("what", EXPIRING)
def test_a_transaction_opened_in_time_does_not_outlive_the_expiry(boss, what):
    expires_in(1.5, what, boss)
    with db("hyperchat_app") as conn, conn.transaction():
        conn.execute("SELECT now()")
        time.sleep(1.7)
        assert boss.spend(conn) == EXPIRING[what][2]
    assert boss.unspent()


@pytest.mark.parametrize("what", EXPIRING)
def test_the_boundary_is_the_expiry_itself(boss, what):
    expires_in(0, what, boss)  # at expires_at it is over
    with db("hyperchat_app") as conn:
        assert boss.spend(conn) == EXPIRING[what][2]
        assert boss.unspent()
        expires_in(5, what, boss)  # just before it is not
        assert boss.spend(conn) == "ok"


@pytest.mark.parametrize("what", EXPIRING)
@pytest.mark.parametrize("held", ["users", "webauthn_credentials", "sessions"])
def test_an_expiry_while_the_consumption_waits_for_a_lock_counts(boss, what, held):
    row = {"users": boss.uid, "webauthn_credentials": boss.passkey, "sessions": boss.sid}[held]
    expires_in(3, what, boss)
    with fixture_db() as holder, db("hyperchat_app") as conn:
        with open_transaction(holder):
            holder.execute(f"SELECT 1 FROM public.{held} WHERE id = %s FOR UPDATE", (row,))
            late = Later(lambda: boss.spend(conn))
            until_waiting(holder)
            time.sleep(3.1)
        assert late.result() == EXPIRING[what][2]
    assert boss.unspent()


# ── both orders of every withdrawal ─────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("how", WITHDRAWALS)
@pytest.mark.parametrize("end", ["COMMIT", "ROLLBACK"])
def test_a_withdrawal_that_came_first_decides(boss, how, end):
    with fixture_db() as first, db("hyperchat_app") as conn:
        with open_transaction(first):
            withdraw(first, how, boss)
            late = Later(lambda: boss.spend(conn))
            until_waiting(first)
            first.execute(end)
        assert late.result() == (WITHDRAWALS[how] if end == "COMMIT" else "ok")
    assert boss.unspent() == (end == "COMMIT")


@pytest.mark.parametrize("how", WITHDRAWALS)
def test_a_withdrawal_that_comes_second_waits_for_the_whole_action(boss, how):
    with db("hyperchat_app") as conn, fixture_db() as second:
        with open_transaction(conn):
            assert boss.spend(conn) == "ok"
            late = Later(lambda: withdraw(second, how, boss))
            until_waiting(conn)
            conn.execute("SELECT pg_sleep(0.2)")  # the action goes on; the approval's rows are still held
            until_waiting(conn)
            conn.execute("COMMIT")
        late.result()
    assert not boss.unspent()


def test_a_spent_approval_is_never_spent_again_and_a_rolled_back_one_is_still_whole(boss):
    with db("hyperchat_app") as conn, db("hyperchat_auth") as other:
        with open_transaction(conn):
            assert boss.spend(conn) == "ok"
            conn.execute("ROLLBACK")
        assert boss.unspent() and boss.spend(conn) == "ok"
        assert boss.spend(conn) == boss.spend(other) == "consumed"


@pytest.mark.parametrize("level", STRICTER)
def test_a_stricter_isolation_level_is_refused(boss, level):
    by = acting_admin()
    with db("hyperchat_app") as conn:
        conn.isolation_level = level
        with pytest.raises(psycopg.errors.InvalidTransactionState, match="READ COMMITTED"), conn.transaction():
            boss.spend(conn)
        with pytest.raises(psycopg.errors.InvalidTransactionState, match="READ COMMITTED"), conn.transaction():
            conn.execute(RECORD, (by.user.id, by.session.id, by.user.id))
    assert boss.unspent()


# ── the record of an action without an approval ─────────────────────────────────────────────────────────────────────

class Signed:
    """An administrator known by a session only."""
    email = fingerprint = None

    def __init__(self) -> None:
        by = acting_admin()
        self.uid, self.sid, self.subject = by.user.id, by.session.id, make_user(f"al-{uuid.uuid4().hex[:8]}" + DOMAIN)
        admin_session(self.uid)  # no substitute either

    def record(self, conn) -> None:
        conn.execute(RECORD, (self.uid, self.sid, self.subject))

    def recorded(self) -> int:
        with fixture_db() as conn:
            return conn.execute("SELECT count(*) FROM public.admin_account_events WHERE subject_id = %s",
                                (self.subject,)).fetchone()[0]


@pytest.mark.parametrize("column", ["idle_expires_at", "absolute_expires_at"])
def test_the_record_refuses_a_session_that_expired_during_the_transaction(column):
    who = Signed()
    with db("hyperchat_app") as conn, pytest.raises(REFUSED, match="live session"), conn.transaction():
        conn.execute("SELECT now()")
        with fixture_db() as other:
            other.execute(f"UPDATE public.sessions SET {column} = clock_timestamp() WHERE id = %s", (who.sid,))
        who.record(conn)
    assert who.recorded() == 0


@pytest.mark.parametrize("how", ["sign out", "switch off", "remove the role"])
def test_the_record_and_a_withdrawal_in_both_orders(how):
    who = Signed()
    with fixture_db() as first, db("hyperchat_app") as conn:
        with open_transaction(first):
            withdraw(first, how, who)
            late = Later(lambda: who.record(conn))
            until_waiting(first)
            first.execute("COMMIT")
        with pytest.raises(REFUSED, match="live session"):
            late.result()
    assert who.recorded() == 0

    who = Signed()
    with db("hyperchat_app") as conn, fixture_db() as second:
        with open_transaction(conn):
            who.record(conn)
            late = Later(lambda: withdraw(second, how, who))
            until_waiting(conn)
            conn.execute("COMMIT")
        late.result()
    assert who.recorded() == 1


# ── two administrators who change each other ────────────────────────────────────────────────────────────────────────

def crossing(a: str, b: str, *works) -> list:
    """They queue behind the two held account rows, so neither has gone on; then they are let go together. In this order
    when both wait for the same row: name that one twice. The answers, or the errors."""
    with fixture_db() as holder:
        holder.execute("BEGIN")
        holder.execute("SELECT 1 FROM public.users WHERE id = ANY(%s::uuid[]) ORDER BY id FOR UPDATE", ([a, b],))
        started = []
        for n, work in enumerate(works, 1):
            started.append(Later(work))
            until_waiting(holder, n)
        holder.execute("COMMIT")
    out = []
    for one in started:
        try:
            out.append(one.result())
        except Exception as exc:  # noqa: BLE001
            out.append(exc)
    return out


def test_two_administrators_who_end_each_others_sessions_queue():
    repo, a, b = repositories()[0], acting_admin(), acting_admin()
    got = crossing(a.user.id, b.user.id, lambda: asyncio.run(repo.revoke_sessions(a, b.user.id)),
                   lambda: asyncio.run(repo.revoke_sessions(b, a.user.id)))
    assert sorted(type(g) is int for g in got) == [False, True], got
    (refused,) = [g for g in got if isinstance(g, Exception)]
    assert isinstance(refused, psycopg.errors.InsufficientPrivilege), got  # their own session had ended: no deadlock
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.sessions WHERE id = ANY(%s::uuid[]) AND revoked_at IS NULL",
                            ([a.session.id, b.session.id],)).fetchone()[0] == 1


def bound(v, who: tuple, action: str, target: str, params: dict) -> Grant:
    uid, sid, auth = who
    g = grant(v, uid, sid, auth, {"action": action, "target": target, "params": params})
    return Grant(g["grant_id"], uid, sid, g["action"], g["target"], g["params_hash"])


@pytest.mark.parametrize("what", ["switch off", "change the address"])
def test_two_administrators_who_change_each_other_with_approvals_queue(verifier, what):  # noqa: F811
    repo = repositories()[0]
    people = [enrolled(verifier, "al-mutual-a"), enrolled(verifier, "al-mutual-b")]

    def change(who, other, n):
        by, target = NS(user=NS(id=who[0]), session=NS(id=who[1])), f"user:{other[0]}"
        if what == "switch off":
            g = bound(verifier, who, "admin.user.change", target, {"is_active": False, "role": "admin", "streamer_id": None})
            return lambda: asyncio.run(repo.update_user(by, other[0], {"is_active": False}, g))[1]
        email = f"al-moved-{n}" + DOMAIN
        g = bound(verifier, who, "admin.user.email", target, {"email": email})
        return lambda: asyncio.run(repo.change_email(by, other[0], email, g))[0]
    got = crossing(people[0][0], people[1][0], change(people[0], people[1], 1), change(people[1], people[0], 2))
    refused = [g for g in got if isinstance(g, Exception)]
    assert len(refused) == 1 and isinstance(refused[0], StepUpRefused), got
    with fixture_db() as conn:  # one change happened, whole; the refused one left its approval and everything else alone
        assert conn.execute("SELECT count(*) FROM public.stepup_grants WHERE user_id = ANY(%s::uuid[]) AND consumed_at IS "
                            "NOT NULL", ([p[0] for p in people],)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM public.users WHERE id = ANY(%s::uuid[]) AND is_active AND email LIKE "
                            "'al-mutual-%%'", ([p[0] for p in people],)).fetchone()[0] == 1


# ── one order for everybody: accounts, approval, passkey, session, creator (the pairs of docs/admin-stepup.md) ───────

def acting(who: tuple) -> NS:
    return NS(user=NS(id=who[0]), session=NS(id=who[1]))


def rename(v, who: tuple, sid: str, name: str, old: str = "Auth Test"):
    """An administrator's rename with its approval, as the route calls it, and the approval's id."""
    g = bound(v, who, "creator.rename", f"creator:{sid}", {"name": name, "old_name": old})
    stepup = StepUp("creator.rename", who[0], who[1], g.grant_id, "draft")
    repo = DashboardRepository(connection_factory(Settings()))
    return (lambda: asyncio.run(repo.change_name(sid, name, actor_user_id=who[0], via="admin", max_changes=3,
                                                 window_days=30, stepup=stepup))), g.grant_id


def with_approval(v, who, sid):
    g = bound(v, who, "creator.soundboard", f"creator:{sid}", {"enabled": True})
    return lambda: asyncio.run(repositories()[0].set_soundboard_eligibility(acting(who), sid, True, g))


# what an administrator does to a creator: the approval first, or the account only
ON_A_CREATOR = {
    "rename": lambda v, who, sid: rename(v, who, sid, "Crossed")[0],
    "soundboard, approval": with_approval,
    "soundboard": lambda v, who, sid: lambda: asyncio.run(
        repositories()[0].set_soundboard_eligibility(acting(who), sid, True)),
    "assign": lambda v, who, sid: lambda: asyncio.run(repositories()[0].assign_owner(acting(who), sid, who[0])),
}
# what another administrator does to that administrator's account and that creator at the same time
ON_BOTH = {
    "transfer": lambda by, who, sid, new: lambda: asyncio.run(repositories()[0].transfer_owner(by, sid, new, who[0]))[0],
    "link": lambda by, who, sid, new: lambda: asyncio.run(
        repositories()[0].update_user(by, who[0], {"streamer_id": sid}))[1],
}


@pytest.mark.parametrize("first", ["creator", "account"])
@pytest.mark.parametrize("both", ON_BOTH)
@pytest.mark.parametrize("one", ON_A_CREATOR)
def test_an_account_and_its_creator_are_always_locked_in_that_order(verifier, one, both, first):  # noqa: F811
    """Pairs 5, 6, 8 and 9. Whoever is second waits, and then finds the first one's result: no deadlock."""
    who, by = enrolled(verifier, "al-owner"), acting_admin()
    sid, new = make_streamer("authtest-al-cross", user_id=who[0]), make_user("al-new" + DOMAIN)
    works = [ON_A_CREATOR[one](verifier, who, sid), ON_BOTH[both](by, who, sid, new)]
    got = crossing(who[0], who[0], *(works if first == "creator" else works[::-1]))
    mine, other = got if first == "creator" else got[::-1]
    assert other == ("ok" if both == "transfer" else ["streamer_id"]), got
    if one == "assign":  # the creator has an owner in either order
        assert mine[0] == "claimed", got
    elif first == "account":  # the other one signs `who` out, so when it came first the action is refused
        assert isinstance(mine, (StepUpRefused, psycopg.errors.InsufficientPrivilege)), got
    else:
        assert not isinstance(mine, Exception), got
    with fixture_db() as conn:
        owner, name, soundboard = conn.execute(
            "SELECT user_id::text, streamer_name, soundboard_enabled FROM public.streamers WHERE id = %s", (sid,)).fetchone()
        assert conn.execute("SELECT count(*) FROM public.stepup_grants WHERE user_id = %s AND consumed_at IS NOT NULL",
                            (who[0],)).fetchone()[0] == (one in ("rename", "soundboard, approval")
                                                         and not isinstance(mine, Exception))
    assert owner == (new if both == "transfer" else who[0])
    assert (name == "Crossed") == (one == "rename" and not isinstance(mine, Exception))
    assert soundboard == (one.startswith("soundboard") and not isinstance(mine, Exception))


def without_an_approval(what: str, uid: str, target: str):  # an invitation: the application; otherwise the creator
    """Never committed: a kept restriction event stops every later test's donations (KYC witness)."""
    role, sql, args = {
        "suspend": ("hyperchat_lifecycle", "SELECT public.kyc_change_creator_status(%s, 'suspend', 'active', %s, 'x', NULL)",
                    (target, uid)),
        "restrict": ("hyperchat_app", "SELECT public.kyc_restrict_creator(%s, 'admin_hold', 'x', %s)::text", (target, uid)),
        "invite": ("hyperchat_lifecycle", "SELECT o_result FROM public.onboarding_issue_invite(%s, %s, 7, %s, false)",
                   (target, sha256_hex(uuid.uuid4().hex), uid)),
    }[what]

    def work():
        with db(role) as conn, conn.transaction(force_rollback=True):
            return conn.execute(sql, args).fetchone()[0]
    return work


@pytest.mark.parametrize("first", ["creator", "account"])
@pytest.mark.parametrize("both", ON_BOTH)
@pytest.mark.parametrize("what", ["suspend", "restrict", "invite"])
def test_an_action_without_an_approval_locks_the_account_before_the_creator_too(what, both, first):
    """Pair 7. The invitation is for a creator without an owner: the transfer then takes the same locks and refuses."""
    a, by = acting_admin(), acting_admin()
    who, unclaimed = (a.user.id, a.session.id), what == "invite"
    target = sid = make_streamer("authtest-al-cross", user_id=None if unclaimed else who[0])
    if unclaimed:
        target = signup("al-cross")
        with fixture_db() as conn:
            conn.execute("UPDATE public.user_signups SET review_status = 'approved', streamer_id = %s WHERE id = %s",
                         (sid, target))
    works = [without_an_approval(what, who[0], target), ON_BOTH[both](by, who, sid, make_user("al-new" + DOMAIN))]
    got = crossing(who[0], who[0], *(works if first == "creator" else works[::-1]))
    mine, other = got if first == "creator" else got[::-1]
    assert other == (["streamer_id"] if both == "link" else "unclaimed" if unclaimed else "ok"), got
    signed_out = first == "account" and other != "unclaimed"
    if what == "restrict":
        assert isinstance(mine, psycopg.errors.InsufficientPrivilege) == signed_out, got
        assert signed_out or uuid.UUID(mine), got
    else:
        assert mine == ("not_authorized" if signed_out else "ok"), got


def test_two_account_changes_lock_all_administrators_in_the_same_order():
    """Pair 3."""
    repo, a, b = repositories()[0], acting_admin(), acting_admin()
    make_user("al-spare" + DOMAIN, role="admin")
    c, d = make_admin("al-third" + DOMAIN), make_admin("al-fourth" + DOMAIN)
    got = crossing(c, d, lambda: asyncio.run(repo.update_user(a, c, {"role": "user"}))[1],
                   lambda: asyncio.run(repo.update_user(b, d, {"role": "user"}))[1])
    assert got == [["role"], ["role"]]


def test_an_administrator_promoted_in_that_instant_is_not_counted_and_a_repeated_request_succeeds(strict_scratch_db):
    """Pair 4, a deliberate refusal: nothing is changed."""
    repo, by = repositories()[0], acting_admin()  # who cannot sign in, so does not count
    last, late = make_admin("al-last" + DOMAIN), make_user("al-promoted" + DOMAIN)
    account = ("SELECT u.role, u.is_active, (SELECT count(*) FROM public.sessions s WHERE s.user_id = u.id AND s.revoked_at "
               "IS NULL), (SELECT count(*) FROM public.admin_account_events e WHERE e.subject_id = u.id) "
               "FROM public.users u WHERE u.id = %s")

    def demote():
        return asyncio.run(repo.update_user(by, last, {"role": "user"}))[1]
    with fixture_db() as holder, fixture_db() as conn:
        before = conn.execute(account, (last,)).fetchone()
        with open_transaction(holder):
            holder.execute("SELECT 1 FROM public.users WHERE id = %s FOR UPDATE", (last,))
            waiting = Later(demote)
            until_waiting(holder)  # it has read the list of administrators
            conn.execute("UPDATE public.users SET role = 'admin' WHERE id = %s", (late,))
        with pytest.raises(LastAdminError):
            waiting.result()
        assert conn.execute(account, (last,)).fetchone() == before
        assert demote() == ["role"]


@pytest.mark.parametrize("first", ["approve", "recover"])
def test_the_operator_approves_a_passkey_and_recovers_the_same_administrator(verifier, first):  # noqa: F811
    """Pair 10."""
    uid, sid, _ = enrolled(verifier, "al-operator")
    who = NS(uid=uid, sid=sid, email="al-operator" + DOMAIN, fingerprint=register(verifier, uid, sid)[1])

    def recover():
        with fixture_db() as conn:
            withdraw(conn, "recover", who)
    works = [lambda: approve(who.email, who.fingerprint), recover]
    got = crossing(uid, uid, *(works if first == "approve" else works[::-1]))
    assert not any(isinstance(g, Exception) for g in got), got
    with fixture_db() as conn:  # whoever came first, the recovery leaves no passkey that works
        assert conn.execute("SELECT count(*) FROM public.webauthn_credentials WHERE user_id = %s AND status = 'active'",
                            (uid,)).fetchone()[0] == 0


def test_an_account_change_does_not_wait_for_links_the_clean_up_deletes():
    """Pair 12: the clean-up holds the long expired links; the others are still marked as used."""
    uid = make_user("al-links" + DOMAIN)
    tables = ("password_reset_tokens", "user_email_tokens")
    with fixture_db() as conn:
        for table in tables:
            for age in ("- interval '2 days'", "+ interval '1 hour'"):
                conn.execute(f"INSERT INTO public.{table} (user_id, token_hash, created_at, expires_at) VALUES "
                             f"(%s, %s, now() - interval '3 days', now() {age})", (uid, sha256_hex(uuid.uuid4().hex)))
        with fixture_db() as holder, open_transaction(holder):
            for table in tables:
                assert holder.execute(f"SELECT 1 FROM public.{table} WHERE user_id = %s AND expires_at < now() - "
                                      "interval '1 day' FOR UPDATE", (uid,)).rowcount == 1
            got = asyncio.run(repositories()[0].change_email(acting_admin(), uid, "al-links-new" + DOMAIN))
            assert got[0] == "ok" and got[2]["reset_tokens_burned"] == 1
        for table in tables:
            assert conn.execute(f"SELECT expires_at > now(), used_at IS NOT NULL FROM public.{table} WHERE user_id = %s "
                                "ORDER BY expires_at", (uid,)).fetchall() == [(False, False), (True, True)]


# ── what a reordered operation answers ──────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("meanwhile", ["the same name", "another name", "the limit is reached"])
def test_a_rename_that_changes_nothing_does_not_spend_its_approval(verifier, meanwhile):  # noqa: F811
    who, sid = enrolled(verifier, "al-rename"), make_streamer("authtest-al-rename")
    work, grant_id = rename(verifier, who, sid, "Wanted")
    with fixture_db() as holder:
        with open_transaction(holder):
            holder.execute("SELECT 1 FROM public.streamers WHERE id = %s FOR UPDATE", (sid,))
            late = Later(work)
            until_waiting(holder)  # its approval is spent, not committed
            if meanwhile == "the limit is reached":
                holder.execute("INSERT INTO public.streamer_name_changes (streamer_id, old_name, new_name, actor_user_id, "
                               "actor_via) SELECT %s, 'x', 'y', %s, 'owner' FROM generate_series(1, 3)", (sid, who[0]))
            else:
                holder.execute("UPDATE public.streamers SET streamer_name = %s WHERE id = %s",
                               ("Wanted" if meanwhile == "the same name" else "Elsewhere", sid))
            holder.execute("COMMIT")
        if meanwhile == "another name":
            with pytest.raises(StepUpRefused, match="step_up_refused") as refused:
                late.result()
            assert refused.value.detail == "mismatch"
        else:
            assert late.result() == (("unchanged", 3) if meanwhile == "the same name" else ("limited", 0))
        assert holder.execute("SELECT consumed_at IS NULL AND claimed_at IS NULL FROM public.stepup_grants WHERE id = %s",
                              (grant_id,)).fetchone()[0]
        assert holder.execute("SELECT count(*) FROM public.streamer_name_changes WHERE streamer_id = %s AND actor_via = "
                              "'admin'", (sid,)).fetchone()[0] == 0
        assert holder.execute("SELECT streamer_name FROM public.streamers WHERE id = %s", (sid,)).fetchone()[0] == {
            "the same name": "Wanted", "another name": "Elsewhere", "the limit is reached": "Auth Test"}[meanwhile]


@pytest.mark.parametrize("how", WITHDRAWALS)
@pytest.mark.parametrize("first", ["withdrawal", "rename"])
def test_a_rename_and_the_end_of_what_its_approval_rests_on_in_both_orders(boss, verifier, how, first):  # noqa: F811
    """Whoever is second waits. The administrator's other session and passkey are no substitute."""
    sid = make_streamer("authtest-al-rename-end")
    work, grant_id = rename(verifier, (boss.uid, boss.sid, boss.auth), sid, "Wanted")
    with fixture_db() as holder, fixture_db() as other:
        with open_transaction(holder):
            if first == "withdrawal":
                withdraw(holder, how, boss)
                late = Later(work)
                until_waiting(holder)
            else:  # the approval is spent, the creator not yet changed
                holder.execute("SELECT 1 FROM public.streamers WHERE id = %s FOR UPDATE", (sid,))
                late = Later(work)
                until_waiting(holder)
                ended = Later(lambda: withdraw(other, how, boss))
                until_waiting(holder, 2)
            holder.execute("COMMIT")
        if first == "withdrawal":
            with pytest.raises(StepUpRefused) as refused:
                late.result()
            assert refused.value.detail == WITHDRAWALS[how]
        else:
            assert late.result() == ("applied", 2)
            ended.result()
    renamed = first == "rename"
    with fixture_db() as conn:
        assert conn.execute("SELECT streamer_name FROM public.streamers WHERE id = %s",
                            (sid,)).fetchone()[0] == ("Wanted" if renamed else "Auth Test")
        assert conn.execute("SELECT old_name, new_name, actor_user_id::text, actor_via FROM public.streamer_name_changes "
                            "WHERE streamer_id = %s", (sid,)).fetchall() == (
                                [("Auth Test", "Wanted", boss.uid, "admin")] if renamed else [])
        assert conn.execute("SELECT consumed_at IS NOT NULL FROM public.stepup_grants WHERE id = %s",
                            (grant_id,)).fetchone()[0] == renamed


def test_the_same_soundboard_change_twice_at_once_is_recorded_once():
    by, sid, repo = acting_admin(), make_streamer("authtest-al-twice"), repositories()[0]

    def change():
        return asyncio.run(repo.set_soundboard_eligibility(by, sid, True))
    with fixture_db() as holder:
        with open_transaction(holder):
            holder.execute("SELECT 1 FROM public.streamers WHERE id = %s FOR UPDATE", (sid,))
            both = [Later(change), Later(change)]
            until_waiting(holder, 2)
        assert sorted(one.result() for one in both) == [False, True]  # the value each one found
        assert holder.execute("SELECT count(*) FROM public.admin_account_events WHERE subject_id = %s", (sid,)
                              ).fetchone()[0] == 1


def test_a_transfer_refuses_a_bad_approval_before_it_looks_at_the_owner(verifier):  # noqa: F811
    who, owner, new = enrolled(verifier, "al-transfer"), make_user("al-tr-old" + DOMAIN), make_user("al-tr-new" + DOMAIN)
    sid = make_streamer("authtest-al-transfer", user_id=owner)
    good = bound(verifier, who, "creator.owner.transfer", f"creator:{sid}", {"user_id": new, "expected_owner_id": new})

    def transfer(g):
        return asyncio.run(repositories()[0].transfer_owner(acting(who), sid, new, new, g))[0]
    with pytest.raises(StepUpRefused):
        transfer(dataclasses.replace(good, params_hash="0" * 64))
    assert transfer(good) == "owner_changed"
    with fixture_db() as conn:
        assert conn.execute("SELECT consumed_at IS NULL FROM public.stepup_grants WHERE id = %s", (good.grant_id,)
                            ).fetchone()[0]
        assert conn.execute("SELECT user_id::text FROM public.streamers WHERE id = %s", (sid,)).fetchone()[0] == owner


@pytest.mark.parametrize("route", ["logout", "logout-all"])
def test_a_sign_out_that_waits_too_long_ends_nothing_and_says_so(monkeypatch, request, route):
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=1500")  # 15 seconds for the API's roles (roles.sql)
    client = request.getfixturevalue("app")
    uid = make_user("al-out" + DOMAIN)
    headers = csrf_headers(login(client, "al-out" + DOMAIN))
    with fixture_db() as holder:
        with open_transaction(holder):  # as an action of this person holds it
            assert holder.execute("SELECT 1 FROM public.sessions WHERE user_id = %s AND revoked_at IS NULL FOR SHARE",
                                  (uid,)).rowcount == 1
            r = client.post(f"/api/v1/auth/{route}", headers=headers)
            assert (r.status_code, r.json()) == (503, {"error": SIGN_OUT_WAITED}), r.text
            assert "set-cookie" not in r.headers
            assert client.get("/api/v1/auth/session").status_code == 200  # still signed in
        assert client.post(f"/api/v1/auth/{route}", headers=headers).status_code == 200
    assert client.get("/api/v1/auth/session").status_code == 401


@pytest.mark.parametrize("held", ["the account", "its session"])
def test_an_administrator_who_waits_too_long_to_end_sessions_ends_none_and_is_told(monkeypatch, request, held):
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=1500")  # 15 seconds for the API's roles (roles.sql)
    client, who = request.getfixturevalue("app"), Signed()
    make_admin("al-revoker" + DOMAIN)
    headers, target = csrf_headers(login(client, "al-revoker" + DOMAIN)), who.uid
    path = f"/api/v1/admin/users/{target}/sessions/revoke"
    lock = {"the account": "SELECT 1 FROM public.users WHERE id = %s FOR SHARE",
            "its session": "SELECT 1 FROM public.sessions WHERE user_id = %s AND revoked_at IS NULL FOR SHARE"}[held]

    def state(conn):
        return conn.execute("SELECT (SELECT count(*) FROM public.sessions WHERE user_id = %s AND revoked_at IS NULL), "
                            "(SELECT count(*) FROM public.admin_account_events WHERE subject_id = %s)",
                            (target, target)).fetchone()
    with fixture_db() as holder:
        live, _ = before = state(holder)
        assert live > 0
        with open_transaction(holder):
            holder.execute(lock, (target,))
            r = client.post(path, headers=headers)
            assert (r.status_code, r.json()) == (503, {"error": SESSIONS_WAITED, "code": "sessions_busy"}), r.text
        assert state(holder) == before  # no session ended, nothing recorded
        assert client.post(path, headers=headers).json() == {"sessions_revoked": live}
        assert state(holder) == (0, before[1] + 1)


@pytest.mark.parametrize("held", ["the account", "its session"])
@pytest.mark.parametrize("what", ["account", "email", "owner"])
def test_a_change_that_waits_too_long_changes_nothing_and_says_so(monkeypatch, request, what, held):
    """The sessions come last: with one of them held, the change itself is already written and must roll back."""
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=1500")  # 15 seconds for the API's roles (roles.sql)
    client, uid, new = request.getfixturevalue("app"), make_user("al-busy" + DOMAIN), make_user("al-busy-new" + DOMAIN)
    sid = make_streamer("authtest-al-busy", user_id=uid)
    make_admin("al-changer" + DOMAIN)
    headers = csrf_headers(login(client, "al-changer" + DOMAIN))
    method, path, body = {
        "account": ("PATCH", f"users/{uid}", {"is_active": False}),
        "email": ("PUT", f"users/{uid}/email", {"email": "al-busy-moved" + DOMAIN}),
        "owner": ("POST", f"creators/{sid}/owner/transfer", {"user_id": new, "expected_owner_id": uid})}[what]
    lock = {"the account": "SELECT 1 FROM public.users WHERE id = %s FOR SHARE",
            "its session": "SELECT 1 FROM public.sessions WHERE user_id = %s AND revoked_at IS NULL FOR SHARE"}[held]

    def state(conn):
        return conn.execute(
            "SELECT u.is_active, u.email::text, (SELECT user_id::text FROM public.streamers WHERE id = %s), (SELECT "
            "count(*) FROM public.sessions WHERE user_id = u.id AND revoked_at IS NULL), (SELECT count(*) FROM "
            "public.admin_account_events WHERE subject_id IN (u.id, %s)) FROM public.users u WHERE u.id = %s",
            (sid, sid, uid)).fetchone()
    with fixture_db() as holder:
        admin_session(uid)
        before = state(holder)
        assert before[:3] == (True, "al-busy" + DOMAIN, uid) and before[3] > 0
        with open_transaction(holder):
            assert holder.execute(lock, (uid,)).rowcount > 0
            r = client.request(method, f"/api/v1/admin/{path}", json=body, headers=headers)
            assert (r.status_code, r.json()) == (503, {"error": CHANGE_WAITED, "code": "change_busy"}), r.text
        assert state(holder) == before
        assert client.request(method, f"/api/v1/admin/{path}", json=body, headers=headers).status_code == 200
        after = state(holder)
        assert after[:3] != before[:3] and after[3] == 0 and after[4] > before[4]


@pytest.mark.parametrize("what", ["first owner", "new creator", "soundboard", "status"])
def test_a_creator_change_that_waits_too_long_changes_nothing_and_says_so(monkeypatch, request, what):
    """The new creator is already written when its record waits for the administrator's account; the others wait for
    the creator."""
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=1500")  # 15 seconds for the API's roles (roles.sql)
    client, uid, slug = request.getfixturevalue("app"), make_user("al-first" + DOMAIN), "authtest-al-waits"
    by = make_admin("al-creators" + DOMAIN)
    headers = csrf_headers(login(client, "al-creators" + DOMAIN))
    client.app_state.admin.payment_accounts = frozenset({"primary"})  # a new creator must name a configured one
    sid = None if what == "new creator" else make_streamer(slug, user_id=None if what == "first owner" else uid)
    method, path, body = {
        "first owner": ("POST", f"/{sid}/owner", {"user_id": uid}),
        "new creator": ("POST", "", {"slug": slug, "name": "Waits", "razorpay_account": "primary"}),
        "soundboard": ("PUT", f"/{sid}/soundboard", {"enabled": True}),
        "status": ("POST", f"/{sid}/suspend", {"expected_status": "active", "reason": "waits"})}[what]
    lock = (("SELECT 1 FROM public.users WHERE id = %s FOR NO KEY UPDATE", (by,)) if what == "new creator" else
            ("SELECT 1 FROM public.streamers WHERE id = %s FOR SHARE", (sid,)))

    def state(conn):
        return conn.execute(
            "SELECT s.user_id::text, s.soundboard_enabled, s.status, (SELECT count(*) FROM public.admin_account_events "
            "WHERE subject_id = s.id) + (SELECT count(*) FROM public.creator_status_events WHERE streamer_id = s.id) "
            "FROM public.streamers s WHERE s.streamer_slug = %s", (slug,)).fetchone()
    with fixture_db() as holder:
        before = state(holder)
        assert (before is None) == (what == "new creator")
        with open_transaction(holder):
            assert holder.execute(*lock).rowcount == 1
            r = client.request(method, f"/api/v1/admin/creators{path}", json=body, headers=headers)
            assert (r.status_code, r.json()) == (503, {"error": CHANGE_WAITED, "code": "change_busy"}), r.text
        assert state(holder) == before
        r = client.request(method, f"/api/v1/admin/creators{path}", json=body, headers=headers)
        assert r.status_code in (200, 201), r.text
        after = state(holder)
        assert after[:3] != (before or ())[:3] and after[3] > (before[3] if before else 0)


# ── what only the time changes for ──────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("table, column", [("sessions", "idle_expires_at"), ("sessions", "absolute_expires_at"),
                                           ("session_assurance", "expires_at")])
def test_a_confirmed_session_counts_as_confirmed_only_until_its_expiry(boss, verifier, table, column):  # noqa: F811
    options = run(verifier.assertion_options(boss.uid, boss.sid, "session.aal2", "session", {}))
    run(verifier.assertion_verify(boss.uid, boss.sid, options["challenge_id"], boss.auth.assert_(options["public_key"])))
    aal = "SELECT public.stepup_session_aal(%s)"
    with db("hyperchat_app") as conn, conn.transaction():
        assert conn.execute(aal, (boss.sid,)).fetchone()[0] == 2
        with guards_off("session_assurance") as other:
            other.execute(f"UPDATE public.{table} SET {column} = clock_timestamp() WHERE "
                          f"{'id' if table == 'sessions' else 'session_id'} = %s", (boss.sid,))
        assert conn.execute(aal, (boss.sid,)).fetchone()[0] == 1


@pytest.mark.parametrize("column", ["idle_expires_at", "absolute_expires_at"])
def test_an_expired_session_gets_no_challenge_and_is_not_extended_in_an_older_transaction(boss, column):
    built = canonical.build(rp_id=RP, admin_id=boss.uid, session_id=boss.sid, **ACTIVATE)
    with db("hyperchat_stepup") as conn, db("hyperchat_app") as api, conn.transaction(), api.transaction():
        conn.execute("SELECT now()"), api.execute("SELECT now()")
        with fixture_db() as other:
            other.execute(f"UPDATE public.sessions SET {column} = clock_timestamp() WHERE id = %s", (boss.sid,))
        with pytest.raises(REFUSED, match="live session"), conn.transaction():
            conn.execute("INSERT INTO public.stepup_challenges (user_id, session_id, purpose, action, target, params_hash, "
                         "canonical, challenge, expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, to_timestamp(%s))",
                         (boss.uid, boss.sid, built.purpose, built.action, built.target, built.params_hash, built.canonical,
                          built.challenge, built.expires_at))
        with pytest.raises(REFUSED), api.transaction():
            api.execute("UPDATE public.sessions SET idle_expires_at = LEAST(absolute_expires_at, now() + interval '1 hour') "
                        "- interval '1 second' WHERE id = %s", (boss.sid,))


def test_a_session_that_expires_while_its_refresh_waits_is_signed_out_not_an_error():
    uid, digest = make_user("al-touch" + DOMAIN), sha256_hex(uuid.uuid4().hex)
    with fixture_db() as conn:
        sid = conn.execute(
            "INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, last_seen_at, idle_expires_at, "
            "absolute_expires_at) VALUES (%s, %s, repeat('a', 64), now() - interval '1 hour', clock_timestamp() + "
            "interval '3 seconds', now() + interval '1 day') RETURNING id", (uid, digest)).fetchone()[0]
    with fixture_db() as holder:
        with open_transaction(holder):
            holder.execute("SELECT 1 FROM public.sessions WHERE id = %s FOR SHARE", (sid,))  # as an action holds it
            late = Later(lambda: accept("creator", digest, touch=60))
            until_waiting(holder)
            time.sleep(3.1)
        assert late.result() is False


# ── the verifier's own checks (app.stepup.verifier) ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("held, code", [("challenge", (409, "challenge_expired")), ("session", (403, "session_invalid"))])
def test_the_verifier_counts_an_expiry_while_it_waits(boss, verifier, held, code):  # noqa: F811
    options = run(verifier.assertion_options(boss.uid, boss.sid, **ACTIVATE))
    answer = boss.auth.assert_(options["public_key"])
    if held == "challenge":
        with guards_off("stepup_challenges") as conn:
            conn.execute("UPDATE public.stepup_challenges SET expires_at = clock_timestamp() + interval '3 seconds' "
                         "WHERE id = %s", (options["challenge_id"],))
        lock = "SELECT 1 FROM public.stepup_challenges WHERE id = %s FOR UPDATE", (options["challenge_id"],)
    else:
        expires_in(3, "idle", boss)
        lock = "SELECT 1 FROM public.users WHERE id = %s FOR UPDATE", (boss.uid,)
    with fixture_db() as holder:
        with open_transaction(holder):
            holder.execute(*lock)
            late = Later(lambda: refusal(verifier.assertion_verify(boss.uid, boss.sid, options["challenge_id"], answer)))
            until_waiting(holder)
            time.sleep(3.1)
        assert late.result() == code


def test_a_session_ended_while_the_verifier_waits_for_the_account_is_not_used(boss, verifier):  # noqa: F811
    with fixture_db() as first:
        with open_transaction(first):
            first.execute("SELECT 1 FROM public.users WHERE id = %s FOR UPDATE", (boss.uid,))
            withdraw(first, "sign out", boss)
            late = Later(lambda: refusal(verifier.assertion_options(boss.uid, boss.sid, **ACTIVATE)))
            until_waiting(first)
            first.execute("COMMIT")
        assert late.result() == (403, "session_invalid")
