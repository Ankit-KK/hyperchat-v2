"""Q-42 on PostgreSQL 17 (migration 0121): a creator sees their own OBS link again.

  * only the present owner, signed in within 15 minutes; never a linked account or an administrator; every showing is
    recorded and limited, and the link is in no log
  * a replaced, revoked, expired or older link is not shown; a lost key or a moved value shows nothing
  * the database clears the sealed value itself when a link ends or the owner changes, whoever does it
  * a transfer at the same moment: the previous owner is never shown the link after it, and never makes, replaces or
    is shown one with a request that was already past its access check
  * a link made in another database (a restored backup) is accepted nowhere; the restore step revokes every link
"""

import asyncio
import os
import re
import secrets
import subprocess
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

import psycopg
import pytest

from app.backup import obs_links
from app.obs.links import seal
from app.obs.tokens import OwnerChanged, TokenRepository
from app.realtime.payloads import RealtimeRepository
from app.security.crypto import sha256_hex
from app.security.pg_stores import PostgresObsTokenStore
from tests.backup.test_restore_check import _pg_bin, _server_major
from tests.backup.test_restore_databases import only
from tests.integration import (
    DOMAIN,
    ORIGIN,
    PG_HOST,
    csrf_headers,
    db,
    fixture_db,
    login,
    make_streamer,
    make_user,
    new_browser,
    requires_db,
    target,
)
from tests.jobs.test_jobs_db import factory, run

pytestmark = requires_db
KEYS = {1: b"k" * 32}
OBS_TOKEN = re.compile(r"obs_[0-9a-f]{64}")


@pytest.fixture(autouse=True)
def no_link_in_any_log(app):
    """Q-126: whatever a test does (a showing, every refusal, a lost key), no OBS token reaches a log line."""
    yield
    # httpx is the test's own client logging the URLs it requests (an OBS source's ?token=); the server's lines are
    # all the others
    text = "\n".join(r for r in app.app_state.log_capture.records if "'name': 'httpx'" not in r)
    assert not OBS_TOKEN.search(text) and "#token=" not in text and "?token=obs_" not in text


@pytest.fixture
def on(app):
    """The app with a key, as the server has it once the feature is switched on."""
    app.app_state.obs.tokens.keys = dict(KEYS)
    return app


def browser(app, email):
    b = new_browser(app)
    r = login(b, email)
    assert r.status_code == 200, r.text
    return b, csrf_headers(r)


def creator(app, name):
    slug = f"authtest-0121-{name}"
    uid = make_user(f"0121-{name}{DOMAIN}")
    sid = make_streamer(slug, user_id=uid)
    b, h = browser(app, f"0121-{name}{DOMAIN}")
    return b, h, sid, uid, f"/api/v1/dashboard/streamers/{slug}/obs-tokens"


def make_link(b, h, base):
    r = b.post(base, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["token"]["id"], r.json()["player_url"].split("#token=")[1]


def reveal(b, h, base, token_id):
    return b.post(f"{base}/{token_id}/reveal", headers=h)


def refused(r, status, reason):
    assert r.status_code == status, r.text
    assert r.json()["code"] == reason and "#token=" not in r.text
    assert r.headers["cache-control"] == "no-store"  # Q-126: no refusal is cached either
    return True


def recorded(sid):
    with db() as conn:
        return conn.execute("SELECT token_id::text, user_id::text FROM public.obs_link_reveals WHERE streamer_id = %s",
                            (sid,)).fetchall()


def sealed(token_id):
    with db() as conn:
        return conn.execute("SELECT token_sealed, token_key_id FROM public.obs_tokens WHERE id = %s",
                            (token_id,)).fetchone()


def accepted(token) -> bool:
    return run(PostgresObsTokenStore(factory()).validate(sha256_hex(token))) is not None


def age_sessions(uid, minutes):
    with fixture_db() as conn:
        conn.execute("UPDATE public.sessions SET created_at = now() - make_interval(secs => %s) WHERE user_id = %s",
                     (minutes * 60, uid))


# ── who, and how often ──────────────────────────────────────────────────────

def test_the_owner_sees_the_same_link_again_and_it_is_recorded_but_never_logged(on):
    b, h, sid, uid, base = creator(on, "owner")
    token_id, token = make_link(b, h, base)
    (listed,) = b.get(base).json()["tokens"]
    assert listed["can_show"] is True and token not in str(listed)
    again = reveal(b, h, base, token_id)
    assert again.status_code == 200 and again.headers["cache-control"] == "no-store"
    assert again.json() == {"player_url": f"https://testserver/obs/player#token={token}",
                            "media_source_url": f"https://testserver/api/v1/obs/audio/next?token={token}"}
    assert recorded(sid) == [(token_id, uid)] and accepted(token)  # nothing was replaced
    text = "\n".join(on.app_state.log_capture.records)
    assert "obs_link_revealed" in text and token not in text and sha256_hex(token) not in text


def test_a_google_sign_in_never_counts_as_a_recent_sign_in(on):
    """Q-126 (owner, 2026-12-16): an existing Google browser session alone never satisfies the recent sign-in. A
    fresh Google sign-in (one click on Google's account chooser) is refused, and so is a fresh password session of an
    account with a linked Google identity; nothing is recorded or logged with the link."""
    from app.auth.google import GoogleIdentity
    _, _, sid, uid, base = creator(on, "google")  # its password session is an hour old below
    b = new_browser(on)
    on.app_state.auth.google.identity = GoogleIdentity(subject="0121-google", email=f"0121-google{DOMAIN}",
                                                       email_verified=True)
    age_sessions(uid, 60)
    start = b.get("/api/v1/auth/google/start", params={"redirect": "/dashboard"}, follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    assert b.get("/api/v1/auth/google/callback", params={"code": "c", "state": state},
                 follow_redirects=False).status_code == 302
    me = b.get("/api/v1/auth/session")
    assert me.status_code == 200, me.text
    h = csrf_headers(me)
    token_id, token = make_link(b, h, base)
    assert refused(reveal(b, h, base, token_id), 403, "obs_link_google_confirmation_required")
    fresh, fh = browser(on, f"0121-google{DOMAIN}")  # a password sign-in this minute: the account is still Google's
    assert refused(reveal(fresh, fh, base, token_id), 403, "obs_link_google_confirmation_required")
    assert recorded(sid) == [] and token not in "\n".join(on.app_state.log_capture.records)


def test_nobody_but_the_present_owner_is_shown_a_link(on):
    b, h, sid, _, base = creator(on, "who")
    token_id, _ = make_link(b, h, base)
    make_user(f"0121-linked{DOMAIN}", streamer_id=sid)
    make_user(f"0121-admin{DOMAIN}", role="admin")
    make_user(f"0121-stranger{DOMAIN}")
    for who in ("linked", "admin", "stranger"):
        other, oh = browser(on, f"0121-{who}{DOMAIN}")
        assert reveal(other, oh, base, token_id).status_code == 403, who
    linked, _ = browser(on, f"0121-linked{DOMAIN}")
    assert [t["can_show"] for t in linked.get(base).json()["tokens"]] == [False]
    assert b.post(f"{base}/{token_id}/reveal", headers=ORIGIN).status_code == 403  # no CSRF token
    assert b.post(f"{base}/{token_id}/reveal", headers={**h, "origin": "https://evil.example"}).status_code == 403
    assert new_browser(on).post(f"{base}/{token_id}/reveal", headers=ORIGIN).status_code in (401, 403)
    b2, h2, _, _, base2 = creator(on, "who2")
    assert refused(reveal(b2, h2, base2, token_id), 404, "obs_token_not_found")  # another creator's link
    assert refused(reveal(b, h, base, "not-a-uuid"), 404, "obs_token_not_found")
    assert recorded(sid) == []


def test_an_administrator_who_owns_a_creator_is_refused(on):
    uid = make_user(f"0121-adminown{DOMAIN}", role="admin")
    sid = make_streamer("authtest-0121-adminown", user_id=uid)
    b, h = browser(on, f"0121-adminown{DOMAIN}")
    base = "/api/v1/dashboard/streamers/authtest-0121-adminown/obs-tokens"
    token_id, _ = make_link(b, h, base)
    assert refused(reveal(b, h, base, token_id), 403, "obs_link_owner_only") and recorded(sid) == []


def test_the_sign_in_must_be_at_most_15_minutes_old(on):
    b, h, sid, uid, base = creator(on, "old")
    token_id, _ = make_link(b, h, base)
    age_sessions(uid, 15.1)
    assert refused(reveal(b, h, base, token_id), 403, "sign_in_again") and recorded(sid) == []
    b, h = browser(on, f"0121-old{DOMAIN}")  # signing in again is enough
    assert reveal(b, h, base, token_id).status_code == 200
    age_sessions(uid, 14.5)
    assert reveal(b, h, base, token_id).status_code == 200


def test_ten_an_hour_for_a_creator_and_thirty_a_day_for_an_account(on):
    b, h, sid, uid, base = creator(on, "limit")
    token_id, _ = make_link(b, h, base)
    assert [reveal(b, h, base, token_id).status_code for _ in range(11)] == [200] * 10 + [429]
    assert len(recorded(sid)) == 10
    codes = []
    for n in range(3):  # the same account's further creators: 10 + 10, then the account's own limit
        slug = f"authtest-0121-limit{n}"
        make_streamer(slug, user_id=uid)
        more = f"/api/v1/dashboard/streamers/{slug}/obs-tokens"
        other, _ = make_link(b, h, more)
        codes += [reveal(b, h, more, other).status_code for _ in range(10)]
    assert codes.count(200) == 20 and codes[-10:] == [429] * 10


# ── which link ──────────────────────────────────────────────────────────────

def test_a_replaced_link_is_not_shown_even_while_it_still_works(on):
    b, h, sid, _, base = creator(on, "grace")
    old, old_token = make_link(b, h, base)
    new, new_token = make_link(b, h, base)
    assert accepted(old_token) and sealed(old) == (None, None)  # its 60 seconds run; the value is already gone
    assert refused(reveal(b, h, base, old), 410, "obs_link_ended")
    assert new_token in reveal(b, h, base, new).text and recorded(sid)[0][0] == new


def test_a_link_made_before_a_page_is_claimed_ends_when_it_is_claimed(on):
    """Q-126 R2, SEC1 2026-12-20: the owner-change trigger also fires on NULL -> user (invite acceptance claims an
    unowned page with auth/repository.py's UPDATE ... AND user_id IS NULL), so a link that existed before the claim
    stops working at the claim. Run as hyperchat_auth, the one runtime role that may claim since 0118; it has no
    right to change a link, the trigger's definer does."""
    _, _, sid, uid, _ = creator(on, "claim")
    token = secrets.token_urlsafe(32)
    with fixture_db() as conn:
        conn.execute("UPDATE public.streamers SET user_id = NULL WHERE id = %s", (sid,))
        conn.execute("INSERT INTO public.obs_tokens (streamer_id, token_hash, is_active) VALUES (%s, %s, true)",
                     (sid, sha256_hex(token)))
    assert accepted(token)
    with db("hyperchat_auth") as conn:
        assert conn.execute("UPDATE public.streamers SET user_id = %s WHERE id = %s AND user_id IS NULL",
                            (uid, sid)).rowcount == 1
    assert not accepted(token)
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.obs_tokens WHERE streamer_id = %s AND (is_active "
                            "OR revoked_at IS NULL OR revoked_at > now())", (sid,)).fetchone()[0] == 0


def test_a_revoked_an_expired_and_an_older_link_are_not_shown(on):
    b, h, sid, _, base = creator(on, "ended")
    revoked, _ = make_link(b, h, base)
    assert b.delete(f"{base}/{revoked}", headers=h).status_code == 200
    assert sealed(revoked) == (None, None) and refused(reveal(b, h, base, revoked), 410, "obs_link_ended")
    expired, _ = make_link(b, h, base)
    with fixture_db() as conn:
        conn.execute("UPDATE public.obs_tokens SET expires_at = now() - interval '1 second' WHERE id = %s", (expired,))
        older = conn.execute("INSERT INTO public.obs_tokens (streamer_id, token_hash) VALUES (%s, %s) RETURNING id::text",
                             (sid, secrets.token_hex(32))).fetchone()[0]  # as every link made before 0121
    assert refused(reveal(b, h, base, expired), 410, "obs_link_ended")
    assert refused(reveal(b, h, base, older), 409, "obs_link_not_stored")
    assert not any(t["can_show"] for t in b.get(base).json()["tokens"]) and recorded(sid) == []


def test_without_a_key_links_are_made_and_work_but_are_not_shown(app):
    assert app.app_state.obs.tokens.keys == {}  # off by default
    b, h, sid, _, base = creator(app, "off")
    token_id, token = make_link(b, h, base)
    assert accepted(token) and sealed(token_id) == (None, None)
    assert b.get(base).json()["tokens"][0]["can_show"] is False
    assert refused(reveal(b, h, base, token_id), 503, "obs_link_reveal_unavailable") and recorded(sid) == []


def test_a_lost_key_or_a_value_from_another_row_shows_nothing(on):
    b, h, sid, _, base = creator(on, "key")
    token_id, token = make_link(b, h, base)
    on.app_state.obs.tokens.keys = {2: b"n" * 32}
    assert refused(reveal(b, h, base, token_id), 503, "obs_link_reveal_unavailable") and accepted(token)
    on.app_state.obs.tokens.keys = dict(KEYS)
    _, _, _, _, base2 = other = creator(on, "key2")
    foreign, foreign_token = make_link(other[0], other[1], base2)
    with fixture_db() as conn:
        conn.execute("UPDATE public.obs_tokens SET token_sealed = (SELECT token_sealed FROM public.obs_tokens "
                     "WHERE id = %s) WHERE id = %s", (foreign, token_id))
    assert refused(reveal(b, h, base, token_id), 503, "obs_link_reveal_unavailable")
    wrong, key_id = seal(KEYS, foreign_token, token_id, sid)  # opens, but is not this link's token
    with fixture_db() as conn:
        conn.execute("UPDATE public.obs_tokens SET token_sealed = %s, token_key_id = %s WHERE id = %s",
                     (wrong, key_id, token_id))
    assert refused(reveal(b, h, base, token_id), 503, "obs_link_reveal_unavailable") and recorded(sid) == []


# ── the database's own rules ────────────────────────────────────────────────

@pytest.mark.parametrize("end", ["is_active = false", "is_active = NULL", "revoked_at = now()",
                                 "revoked_at = now() + interval '60 seconds'"])
@pytest.mark.parametrize("role", ["hyperchat_app", "hyperchat_worker"])
def test_whoever_ends_a_link_clears_its_sealed_value(on, end, role):
    b, h, _, _, base = creator(on, "end")
    token_id, _ = make_link(b, h, base)
    with db(role) as conn:
        conn.execute(f"UPDATE public.obs_tokens SET {end} WHERE id = %s", (token_id,))
    assert sealed(token_id) == (None, None)
    with db(role) as conn:  # and an ended link cannot be given one again
        conn.execute("UPDATE public.obs_tokens SET token_sealed = %s, token_key_id = 1 WHERE id = %s",
                     (b"x" * 96, token_id))
    assert sealed(token_id) == (None, None)


def test_the_check_rule_holds_without_the_trigger(on):
    b, h, _, _, base = creator(on, "check")
    token_id, _ = make_link(b, h, base)
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        conn.execute("ALTER TABLE public.obs_tokens DISABLE TRIGGER obs_tokens_seal")
        with pytest.raises(psycopg.errors.CheckViolation, match="obs_tokens_sealed_only_while_usable"):
            with conn.transaction():
                conn.execute("UPDATE public.obs_tokens SET is_active = false WHERE id = %s", (token_id,))


@pytest.mark.parametrize("role", ["hyperchat_auth", "owner"])  # nobody else changes an owner (0118)
def test_a_new_owner_never_sees_the_previous_owners_link(on, role):
    b, h, sid, _, base = creator(on, f"move{role[-3:]}")
    countdown_id, countdown = make_link(b, h, base)
    token_id, token = make_link(b, h, base)  # the first one is now inside its 60 second countdown
    with db() as conn:
        assert conn.execute("SELECT id::text, revoked_at IS NULL FROM public.obs_tokens WHERE streamer_id = %s "
                            "ORDER BY created_at", (sid,)).fetchall() == [(countdown_id, False), (token_id, True)]
    assert accepted(token) and accepted(countdown)  # the store the overlay, player and realtime auth all use
    assert on.get("/api/v1/obs/session", headers={"x-obs-token": token}).status_code == 200
    new = make_user(f"0121-new{DOMAIN}")
    with (fixture_db() if role == "owner" else db(role)) as conn:
        conn.execute("UPDATE public.streamers SET user_id = %s WHERE id = %s", (new, sid))
    # Q-126 R2: ended at once, in the transfer's own transaction, before the new owner has access
    assert sealed(token_id) == (None, None) and not accepted(token) and not accepted(countdown)
    assert on.get("/api/v1/obs/session", headers={"x-obs-token": token}).status_code == 401
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM public.obs_tokens WHERE streamer_id = %s AND (is_active "
                            "OR revoked_at IS NULL OR revoked_at > now())", (sid,)).fetchone()[0] == 0
    n, nh = browser(on, f"0121-new{DOMAIN}")
    assert refused(reveal(n, nh, base, token_id), 410, "obs_link_ended")
    assert reveal(b, h, base, token_id).status_code == 403
    mine, mine_token = make_link(n, nh, base)
    assert mine_token in reveal(n, nh, base, mine).text
    assert recorded(sid) == [(mine, new)]


def test_the_links_end_in_the_transfers_own_transaction_with_no_right_on_them(on):
    """0118: the transfer is one transaction of hyperchat_auth. The links end inside it, before it commits; one that
    fails later leaves the owner and the links as they were. The role itself can neither end a link nor read its
    stored values."""
    b, h, sid, uid, base = creator(on, "sametx")
    token_id, token = make_link(b, h, base)
    new = make_user(f"0121-sametx-new{DOMAIN}")
    usable = ("SELECT count(*) FROM public.obs_tokens WHERE streamer_id = %s AND (is_active IS TRUE "
              "OR revoked_at IS NULL OR revoked_at > now())")
    with db("hyperchat_auth") as conn:
        with conn.transaction(force_rollback=True):
            conn.execute("UPDATE public.streamers SET user_id = %s WHERE id = %s", (new, sid))
            assert conn.execute(usable, (sid,)).fetchone()[0] == 0
            with db() as other:  # a plain read: accepted() records the use and would wait for this transaction
                assert other.execute(usable, (sid,)).fetchone()[0] == 1
        assert conn.execute(usable, (sid,)).fetchone()[0] == 1
        for denied in ("UPDATE public.obs_tokens SET is_active = false", "SELECT token_hash FROM public.obs_tokens",
                       "SELECT token_sealed FROM public.obs_tokens", "SELECT 1 FROM public.obs_link_reveals"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute(denied)
    assert accepted(token) and token in reveal(b, h, base, token_id).text and recorded(sid) == [(token_id, uid)]


def test_a_transfer_and_a_showing_at_the_same_moment(on):
    b, h, sid, _, base = creator(on, "race")
    token_id, _ = make_link(b, h, base)
    new = make_user(f"0121-racenew{DOMAIN}")
    answers = []
    with fixture_db() as conn:
        with conn.transaction():  # the transfer holds the creator's row, as AdminRepository.transfer_owner does
            conn.execute("SELECT 1 FROM public.streamers WHERE id = %s FOR NO KEY UPDATE", (sid,))
            t = threading.Thread(target=lambda: answers.append(reveal(b, h, base, token_id)))
            t.start()
            t.join(1.5)
            assert t.is_alive() and answers == []  # the showing waits for the transfer
            conn.execute("UPDATE public.streamers SET user_id = %s WHERE id = %s", (new, sid))
        t.join(15)
    assert refused(answers[0], 403, "obs_link_owner_only") and recorded(sid) == []


def test_a_showing_holds_off_a_transfer_until_it_is_recorded(on):
    b, h, sid, uid, base = creator(on, "race2")
    token_id, token = make_link(b, h, base)
    with db() as holder, holder.transaction():  # the showing's lock
        holder.execute("SELECT 1 FROM public.streamers WHERE id = %s FOR SHARE", (sid,))
        with fixture_db() as conn, pytest.raises(psycopg.errors.LockNotAvailable), conn.transaction():
            conn.execute("SET LOCAL lock_timeout = '300ms'")
            conn.execute("UPDATE public.streamers SET user_id = NULL WHERE id = %s", (sid,))
        assert token in reveal(b, h, base, token_id).text  # two showings do not block each other
    assert recorded(sid) == [(token_id, uid)]


# ── a transfer and the making of a link at the same moment (R1, 2026-12-22) ──────────────────────────────

def links(sid) -> list:
    with db() as conn:
        return conn.execute("SELECT id::text, is_active AND (revoked_at IS NULL OR revoked_at > now()), revoked_at "
                            "FROM public.obs_tokens WHERE streamer_id = %s", (sid,)).fetchall()


def move(conn, sid, new) -> None:
    conn.execute("UPDATE public.streamers SET user_id = %s WHERE id = %s", (new, sid))


def waits_for_a_lock(thread) -> None:
    """The thread's statement is waiting for a row lock now (seen in PostgreSQL, not guessed from a pause)."""
    deadline = time.monotonic() + 10
    with fixture_db() as conn:
        conn.execute("RESET ROLE")
        while time.monotonic() < deadline and thread.is_alive():
            if conn.execute("SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a USING (pid) WHERE NOT l.granted "
                            "AND l.locktype IN ('transactionid', 'tuple') AND a.datname = current_database()").fetchone()[0]:
                return
            time.sleep(0.05)
    raise AssertionError("it never waited")


@pytest.mark.parametrize("who", ["owner", "linked", "admin"])
def test_a_link_asked_for_during_a_transfer_is_refused_and_not_made(on, who):
    """The transfer first: the request passed its access check while the transfer was not committed. It waits for it
    and is refused, whoever asks; the previous link is ended by the transfer, not replaced."""
    b, h, sid, _, base = creator(on, f"r1{who}")
    old_id, old = make_link(b, h, base)
    if who != "owner":
        make_user(f"0121-r1by{who}{DOMAIN}", **({"streamer_id": sid} if who == "linked" else {"role": "admin"}))
        b, h = browser(on, f"0121-r1by{who}{DOMAIN}")
    new = make_user(f"0121-r1{who}-new{DOMAIN}")
    answers = []
    with db("hyperchat_auth") as conn:
        with conn.transaction():
            move(conn, sid, new)
            t = threading.Thread(target=lambda: answers.append(b.post(base, headers=h)))
            t.start()
            waits_for_a_lock(t)
            assert answers == []
        t.join(15)
    assert answers[0].status_code == 409 and "#token=" not in answers[0].text, answers[0].text
    assert [(i, usable) for i, usable, _ in links(sid)] == [(old_id, False)] and not accepted(old)


class Held(psycopg.AsyncCursor):
    """create()'s own statements; `locked` False drops the row lock; it stops after the insert until told to go on."""
    locked, inserted, go = True, None, None

    async def execute(self, query, params=None, **kwargs):
        if not self.locked:
            query = query.replace(" FOR SHARE", "")
        result = await super().execute(query, params, **kwargs)
        if self.go is not None and "INSERT INTO public.obs_tokens" in query:
            self.inserted.set()
            assert await asyncio.to_thread(self.go.wait, 30)
        return result


def creating(sid, owner, *, locked, inserted=None, go=None):
    """(thread, results): TokenRepository.create on its own connection, through Held."""
    cursor = type("Cursor", (Held,), {"locked": locked, "inserted": inserted, "go": go})
    results = []

    @asynccontextmanager
    async def connection():
        async with factory()() as conn:
            conn.cursor_factory = cursor
            yield conn

    def make():
        try:
            results.append(run(TokenRepository(connection, factory("hyperchat_auth"), keys=dict(KEYS)
                                               ).create(sid, owner))[0])
        except OwnerChanged as exc:
            results.append(exc)
    return threading.Thread(target=make), results


@pytest.mark.parametrize("locked", [True, False], ids=["as-built", "without-the-lock"])
def test_transfer_first_then_the_link(on, locked):
    """The control without the row lock is the defect: the previous owner's new link works after the transfer."""
    _, _, sid, uid, _ = creator(on, f"r1first{int(locked)}")
    new = make_user(f"0121-r1first{int(locked)}-new{DOMAIN}")
    t, results = creating(sid, uid, locked=locked)
    with db("hyperchat_auth") as conn, conn.transaction():
        move(conn, sid, new)
        t.start()
        if locked:
            waits_for_a_lock(t)
        else:
            t.join(15)
            assert not t.is_alive()  # nothing made it wait
    t.join(15)
    if locked:
        assert isinstance(results[0], OwnerChanged) and links(sid) == []
    else:
        assert accepted(results[0])


@pytest.mark.parametrize("locked", [True, False], ids=["as-built", "without-the-lock"])
def test_the_link_first_then_the_transfer(on, locked):
    """The link is inserted and not committed when the transfer comes: the transfer waits, then ends that link too. The
    control without the row lock: the transfer does not wait, does not see the link, and the link works afterwards."""
    _, _, sid, uid, _ = creator(on, f"r1second{int(locked)}")
    new = make_user(f"0121-r1second{int(locked)}-new{DOMAIN}")
    inserted, go = threading.Event(), threading.Event()
    t, results = creating(sid, uid, locked=locked, inserted=inserted, go=go)

    def transfer():
        with db("hyperchat_auth") as conn:
            move(conn, sid, new)
    mover = threading.Thread(target=transfer)
    t.start()
    try:
        assert inserted.wait(15)
        mover.start()
        if locked:
            waits_for_a_lock(mover)
        else:
            mover.join(15)
            assert not mover.is_alive()
    finally:
        go.set()
        t.join(15)
        mover.join(15)
    assert accepted(results[0]) is not locked
    assert [usable for _, usable, _ in links(sid)] == [not locked]
    with db() as conn:
        assert conn.execute("SELECT user_id::text FROM public.streamers WHERE id = %s", (sid,)).fetchone()[0] == new


@pytest.mark.parametrize("what", ["create", "regenerate", "reveal", "reveal-google"])
def test_a_former_owners_late_request_does_nothing(on, monkeypatch, what):
    """The request passed its access check (and, for Google, holds a confirmation obtained before the transfer), and
    reaches the database after the transfer committed and the new owner made a link."""
    b, h, sid, uid, base = creator(on, f"late-{what}")
    if what == "reveal-google":
        google_on(on)
        link_google(uid, "sub-late")
    old_id = old = None
    if what != "create":
        old_id, old = make_link(b, h, base)
    if what == "reveal-google":
        assert confirm_with_google(on, b, base, "sub-late", int(time.time()) - 5) == "done"
    new = make_user(f"0121-late-{what}-new{DOMAIN}")
    n, nh = browser(on, f"0121-late-{what}-new{DOMAIN}")
    tokens, name = on.app_state.obs.tokens, "reveal" if what.startswith("reveal") else "create"
    real, passed, go = getattr(tokens, name), threading.Event(), threading.Event()

    async def late(*args, **kwargs):
        if not passed.is_set():  # the former owner's request only: the first one
            passed.set()
            assert await asyncio.to_thread(go.wait, 30)
        return await real(*args, **kwargs)
    monkeypatch.setattr(tokens, name, late)
    answers = []
    t = threading.Thread(target=lambda: answers.append(
        reveal(b, h, base, old_id) if name == "reveal" else b.post(base, headers=h)))
    t.start()
    try:
        assert passed.wait(15)
        with db("hyperchat_auth") as conn:
            move(conn, sid, new)
        mine_id, mine = make_link(n, nh, base)
    finally:
        go.set()
        t.join(15)
    if name == "reveal":
        assert refused(answers[0], 403, "obs_link_owner_only")
    else:
        assert answers[0].status_code == 409 and "#token=" not in answers[0].text, answers[0].text
    assert recorded(sid) == [] and accepted(mine) and (old is None or not accepted(old))
    # one usable link: the new owner's, not even scheduled to end
    assert [(i, ends) for i, usable, ends in links(sid) if usable] == [(mine_id, None)]
    if what == "reveal-google":  # not even spent
        with fixture_db() as conn:
            assert conn.execute("SELECT count(*) FROM public.request_nonces WHERE user_id = %s AND nonce LIKE "
                                "'obs-link-confirm:%%'", (uid,)).fetchone()[0] == 0
    assert b.post(base, headers=h).status_code == 403  # and the next request fails its access check


def test_the_record_cannot_be_changed_or_deleted_and_only_the_api_writes_it(on):
    b, h, sid, _, base = creator(on, "perm")
    token_id, _ = make_link(b, h, base)
    assert reveal(b, h, base, token_id).status_code == 200
    writes = ("UPDATE public.obs_link_reveals SET revealed_at = now()", "DELETE FROM public.obs_link_reveals",
              "TRUNCATE public.obs_link_reveals")
    insert = ("INSERT INTO public.obs_link_reveals (token_id, streamer_id, user_id) VALUES (gen_random_uuid(), "
              "gen_random_uuid(), gen_random_uuid())")
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_readonly"):
        for sql in (*writes, *(() if role == "hyperchat_app" else (insert,))):
            with db(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SET default_transaction_read_only = off")  # the privilege refuses, not readonly's default
                conn.execute(sql)
    for role in ("hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle"):
        with db(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT 1 FROM public.obs_link_reveals")
    for sql in writes:  # append-only for the schema owner too
        with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
            conn.execute(sql)
    assert len(recorded(sid)) == 1


# ── after a restore ─────────────────────────────────────────────────────────

def test_a_link_made_in_another_database_is_accepted_nowhere(on):
    b, h, sid, _, base = creator(on, "home")
    token_id, token = make_link(b, h, base)
    digest, store, realtime = sha256_hex(token), PostgresObsTokenStore(factory()), RealtimeRepository(factory())
    with fixture_db() as conn:
        conn.execute("UPDATE public.obs_tokens SET pusher_channel_scope = '{alerts}' WHERE id = %s", (token_id,))
    assert run(store.channel_scope(digest, sid)) == ["alerts"] and run(realtime.obs_token_hashes(sid)) == [digest]
    with fixture_db() as conn:
        conn.execute("UPDATE public.obs_tokens SET home = '1/1' WHERE id = %s", (token_id,))  # as pg_restore leaves it
    assert run(store.validate(digest)) is None and run(store.channel_scope(digest, sid)) is None
    assert run(realtime.obs_token_hashes(sid)) == []
    assert b.get("/api/v1/obs/session", headers={"x-obs-token": token}).status_code == 401
    assert [t["state"] for t in b.get(base).json()["tokens"]] == ["revoked"]
    assert refused(reveal(b, h, base, token_id), 410, "obs_link_ended")


def test_a_real_restore_accepts_no_link_of_the_backup_and_the_step_ends_them_all(on, monkeypatch, capsys):
    major = _server_major()
    pg_bin = _pg_bin(major)
    if pg_bin is None:
        pytest.skip(f"no PostgreSQL {major} binaries matching the test server")
    b, h, sid, uid, base = creator(on, "restore")
    _, token = make_link(b, h, base)
    name, port = target()
    user, copy = os.environ.get("PGUSER", "postgres"), f"hc_restorecheck_{secrets.token_hex(6)}"
    server = ["-h", PG_HOST, "-p", str(port), "-U", user]
    dump = subprocess.run([str(pg_bin / "pg_dump"), *server, "-Fc", name], check=True, capture_output=True).stdout

    def connect():
        return psycopg.AsyncConnection.connect(f"host={PG_HOST} port={port} dbname={copy} user=hyperchat_app",
                                               autocommit=True)

    class Copy:  # the restored database, as the API's connection factory
        def __call__(self):
            return self

        async def __aenter__(self):
            self.conn = await connect()
            return self.conn

        async def __aexit__(self, *exc):
            await self.conn.close()

    with psycopg.connect(host=PG_HOST, port=port, user=user, dbname="postgres", autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{copy}" OWNER hyperchat_owner')
        try:
            subprocess.run([str(pg_bin / "pg_restore"), "--exit-on-error", "--single-transaction", *server, "-d", copy],
                           input=dump, check=True, capture_output=True)
            store = PostgresObsTokenStore(Copy())
            assert run(store.validate(sha256_hex(token))) is None and accepted(token)  # the original is untouched
            fresh, _, _ = run(TokenRepository(Copy(), Copy(), keys=dict(KEYS)).create(sid, uid))
            assert run(store.validate(sha256_hex(fresh))) is not None  # a link made after the restore works
            dsn = f"host={PG_HOST} port={port} user={user} dbname={copy}"

            def verified():  # Q-126 R3: the restored database shows no link until the step verified it
                with psycopg.connect(dsn) as c:
                    return c.execute("SELECT EXISTS (SELECT 1 FROM public.obs_link_restore_checks "
                                     "WHERE home = public.obs_link_home())").fetchone()[0]

            assert verified() is False
            args = ["--dsn", dsn, "--confirm-database", copy]
            only(monkeypatch)
            assert obs_links.main([*args, "--check-only"]) == 1  # not finished while a link is usable
            assert obs_links.main(["--dsn", dsn, "--confirm-database", "another"]) == 2
            assert verified() is False
            assert obs_links.main(args) == 0 and verified() is True
            assert obs_links.main([*args, "--check-only"]) == 0
            out = capsys.readouterr().out
            assert '"still_usable": 0' in out and '"reveal_verified": true' in out
            oid = admin.execute("SELECT oid::bigint FROM pg_database WHERE datname = %s", (copy,)).fetchone()[0]
            assert f'"name": "{copy}", "oid": {oid}' in out
            assert run(store.validate(sha256_hex(fresh))) is None
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{copy}" WITH (FORCE)')



def test_no_link_is_shown_until_a_restore_is_verified(on):
    """Q-126 R3: without this database's row in obs_link_restore_checks (as in a restored database) nothing is shown,
    and no runtime role can write the row. The restore step that writes it is proven on a real restored copy
    (test_a_real_restore_accepts_no_link_of_the_backup_and_the_step_ends_them_all): it would end every link of this
    shared test database here."""
    b, h, sid, _, base = creator(on, "unverified")
    old_id, old = make_link(b, h, base)
    with fixture_db() as conn:
        home = conn.execute("SELECT public.obs_link_home()").fetchone()[0]
        conn.execute("ALTER TABLE public.obs_link_restore_checks DISABLE TRIGGER obs_link_restore_checks_append_only")
        conn.execute("DELETE FROM public.obs_link_restore_checks WHERE home = %s", (home,))  # as after a restore
        conn.execute("ALTER TABLE public.obs_link_restore_checks ENABLE TRIGGER obs_link_restore_checks_append_only")
    try:
        assert refused(reveal(b, h, base, old_id), 503, "obs_link_restore_unverified") and recorded(sid) == []
        for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_readonly"):
            with db(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SET default_transaction_read_only = off")
                conn.execute("INSERT INTO public.obs_link_restore_checks (home, revoked, still_usable) "
                             "VALUES (public.obs_link_home(), 0, 0)")
        with fixture_db() as conn:  # --check-only records nothing
            assert obs_links.run(conn, check_only=True)["reveal_verified"] is False
        assert accepted(old)  # the gate hides links; it never ends one by itself
    finally:
        with fixture_db() as conn:
            conn.execute("INSERT INTO public.obs_link_restore_checks (home, revoked, still_usable) VALUES (%s, 0, 0) "
                         "ON CONFLICT (home) DO NOTHING", (home,))
    assert old in reveal(b, h, base, old_id).text  # this database verified again
    with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
        conn.execute("UPDATE public.obs_link_restore_checks SET revoked = 1")

# ── Q-126: a fresh Google sign-in (auth_time at most 5 minutes old) confirms a Google account ──────────

CALLBACK = "/api/v1/dashboard/obs-links/google/callback"


def google_on(app, enabled=True):
    s = app.app_state.auth.settings
    s.obs_link_google_confirm_enabled = enabled
    s.obs_link_google_redirect_uri = "https://testserver" + CALLBACK


def link_google(uid, subject):
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.user_identities (user_id, provider, provider_subject) VALUES (%s, 'google', %s)",
                     (uid, subject))


def google_creator(app, name):
    b, h, sid, uid, base = creator(app, name)
    link_google(uid, f"sub-{name}")
    return b, h, sid, uid, base


def confirm_with_google(app, b, base, subject, auth_time):
    from app.auth.google import GoogleIdentity
    start = b.get(f"{base}/confirm/google", follow_redirects=False)
    assert start.status_code == 302, start.text
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    assert app.app_state.auth.google.asked[-1] == ("https://testserver" + CALLBACK,
                                                   {"id_token": {"auth_time": {"essential": True}}})
    app.app_state.auth.google.identity = GoogleIdentity(subject=subject, email="g@example.invalid",
                                                        email_verified=True, auth_time=auth_time)
    back = b.get(CALLBACK, params={"code": "c", "state": state}, follow_redirects=False)
    assert back.status_code == 302 and back.headers["cache-control"] == "no-store"
    return parse_qs(urlparse(back.headers["location"]).query)["obs_link_confirm"][0]


def test_a_fresh_google_sign_in_shows_the_link_once(on):
    import httpx
    google_on(on)
    b, h, sid, uid, base = google_creator(on, "gfresh")
    token_id, token = make_link(b, h, base)
    assert refused(reveal(b, h, base, token_id), 403, "obs_link_google_confirmation_required")
    assert confirm_with_google(on, b, base, "sub-gfresh", int(time.time()) - 30) == "done"
    jar = httpx.Cookies(b.cookies)
    shown = reveal(b, h, base, token_id)
    assert shown.status_code == 200 and token in shown.json()["player_url"]
    assert recorded(sid) == [(token_id, uid)]
    assert refused(reveal(b, h, base, token_id), 403, "obs_link_google_confirmation_required")  # the browser forgot it
    b.cookies = jar  # the same confirmation sent again
    assert refused(reveal(b, h, base, token_id), 403, "obs_link_confirmation_used")
    assert recorded(sid) == [(token_id, uid)]


@pytest.mark.parametrize("auth_time,reason", [
    (None, "auth_time_missing"), (-1, "auth_time_invalid"), ("future", "auth_time_in_future"),
    ("stale", "auth_time_stale")])
def test_missing_invalid_future_or_stale_auth_time_confirms_nothing(on, auth_time, reason):
    google_on(on)
    name = "gtime-" + reason.split("_")[-1]
    b, h, sid, _, base = google_creator(on, name)
    token_id, _ = make_link(b, h, base)
    when = {"future": int(time.time()) + 120, "stale": int(time.time()) - 301}.get(auth_time, auth_time)
    assert confirm_with_google(on, b, base, f"sub-{name}", when) == reason
    assert refused(reveal(b, h, base, token_id), 403, "obs_link_google_confirmation_required")
    assert recorded(sid) == []


def test_only_the_owners_own_google_account_session_and_creator_count(on):
    import httpx
    google_on(on)
    b, h, sid, uid, base = google_creator(on, "gbind")
    token_id, _ = make_link(b, h, base)
    link_google(make_user(f"0121-gother{DOMAIN}"), "sub-gother")
    assert confirm_with_google(on, b, base, "sub-gother", int(time.time())) == "not_the_owners_google_account"
    assert confirm_with_google(on, b, base, "sub-unknown", int(time.time())) == "not_the_owners_google_account"
    assert confirm_with_google(on, b, base, "sub-gbind", int(time.time())) == "done"
    jar = httpx.Cookies(b.cookies)
    slug2 = "authtest-0121-gbind2"
    make_streamer(slug2, user_id=uid)  # a second creator of the same owner
    base2 = f"/api/v1/dashboard/streamers/{slug2}/obs-tokens"
    token2, _ = make_link(b, h, base2)
    assert refused(reveal(b, h, base2, token2), 403, "obs_link_confirmation_not_yours")
    other, oh = browser(on, f"0121-gbind{DOMAIN}")  # the same account, another session
    for c in jar.jar:  # only the confirmation: its own session cookie stays
        if c.name == "hc_obs_confirm":
            other.cookies.jar.set_cookie(c)
    assert refused(reveal(other, oh, base, token_id), 403, "obs_link_confirmation_not_yours")
    assert recorded(sid) == []
    with fixture_db() as conn:  # unlinked from Google after confirming: the account is no longer that Google's
        conn.execute("DELETE FROM public.user_identities WHERE user_id = %s", (uid,))
    link_google(uid, "sub-gbind-new")
    assert refused(reveal(b, h, base, token_id), 403, "obs_link_confirmation_not_yours")
    assert recorded(sid) == []


def test_with_the_switch_off_a_google_account_is_never_shown_a_link(on):
    google_on(on, enabled=False)
    b, h, sid, _, base = google_creator(on, "goff")
    token_id, _ = make_link(b, h, base)
    assert refused(b.get(f"{base}/confirm/google", follow_redirects=False), 404, "obs_link_google_confirm_disabled")
    assert refused(b.get(CALLBACK, params={"code": "c", "state": "s"}), 404, "obs_link_google_confirm_disabled")
    assert refused(reveal(b, h, base, token_id), 403, "obs_link_google_confirmation_required")
    assert recorded(sid) == []
    assert on.app_state.auth.settings.__class__().obs_link_google_confirm_enabled is False  # the default


def test_a_linked_account_or_moderator_cannot_start_a_confirmation(on):
    google_on(on)
    b, h, sid, _, base = google_creator(on, "gwho")
    make_user(f"0121-gwho-linked{DOMAIN}", streamer_id=sid)
    other, _ = browser(on, f"0121-gwho-linked{DOMAIN}")
    assert refused(other.get(f"{base}/confirm/google", follow_redirects=False), 403, "obs_link_owner_only")


def test_a_new_link_is_never_a_way_around_the_google_rule(on):
    """Q-130 A: making a link again returns only the NEW link and starts ending every existing one; it never shows an
    existing link, and the old and new links stay refused to a Google account without a fresh confirmation."""
    google_on(on)
    b, h, sid, _, base = google_creator(on, "gregen")
    old_id, old = make_link(b, h, base)
    assert refused(reveal(b, h, base, old_id), 403, "obs_link_google_confirmation_required")
    again = b.post(base, headers=h)
    assert again.status_code == 201, again.text
    assert old not in again.text and again.json()["previous_tokens_revoking"] == 1
    new_id = again.json()["token"]["id"]
    for token_id in (old_id, new_id):
        assert refused(reveal(b, h, base, token_id), 403, "obs_link_google_confirmation_required")
    assert recorded(sid) == []


# ── 0118: linked Google identities are read as hyperchat_auth, within that role's 16 connections ─────────────

@pytest.fixture
def held(on, monkeypatch):
    """Per pool of the running API: how often a connection was taken, the most held at once, and its database role."""
    taken, now, most, roles = Counter(), Counter(), Counter(), {}

    def watch(kind, pool):
        real = pool.connection

        @asynccontextmanager
        async def connection(*args, **kwargs):
            async with real(*args, **kwargs) as conn:
                taken[kind] += 1
                now[kind] += 1
                most[kind], roles[kind] = max(most[kind], now[kind]), conn.info.user
                most["all"] = max(most["all"], now.total())
                try:
                    yield conn
                finally:
                    now[kind] -= 1
        monkeypatch.setattr(pool, "connection", connection)
    for kind, pool in on.app_state.db._pools.items():
        watch(kind, pool)

    def reset():
        assert now.total() == 0
        taken.clear()
        most.clear()
    return taken, most, roles, reset


def test_a_showing_reads_google_identities_as_hyperchat_auth_one_connection_at_a_time(on, held):
    taken, most, roles, reset = held
    google_on(on)
    b, h, sid, uid, base = google_creator(on, "gauth")
    token_id, token = make_link(b, h, base)
    with db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):  # so it cannot be the API's general role
        conn.execute("SELECT provider_subject FROM public.user_identities")
    reset()
    assert confirm_with_google(on, b, base, "sub-gauth", int(time.time()) - 30) == "done"
    assert taken["auth"] == 1 and most["auth"] == most["all"] == 1  # the callback's check of the linked subject
    reset()
    assert token in reveal(b, h, base, token_id).text
    assert roles["auth"] == "hyperchat_auth" and roles["general"] == "hyperchat_app"
    assert taken["auth"] == 1 and most["auth"] == 1  # one read in the whole request
    assert most["all"] == 1  # and no connection of another pool held meanwhile
    assert recorded(sid) == [(token_id, uid)]


def test_many_showings_at_once_stay_within_the_auth_pool(on, held):
    """More showings than the pool has connections: they wait for one, none is refused, the pool never grows. All API
    processes together stay within the role's 16 (test_every_role_can_hold_the_old_and_the_new_processes_at_once)."""
    taken, most, _, reset = held
    size = on.app_state.db._pools["auth"].max_size
    b, h, sid, _, base = creator(on, "burst")
    token_id, _ = make_link(b, h, base)
    reset()
    with ThreadPoolExecutor(4 * size) as threads:
        codes = [f.result().status_code for f in [threads.submit(reveal, b, h, base, token_id)
                                                  for _ in range(4 * size)]]
    assert codes == [200] * (4 * size) and taken["auth"] == 4 * size and most["auth"] <= size
    assert len(recorded(sid)) == 4 * size
