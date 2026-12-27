"""Migration 0118 (row 20.7, Q-16): a creator's sign-in data is read and written only by hyperchat_auth, and only it
changes a creator's owner. Every refusal is tried on the real login of the role, against real PostgreSQL."""

import asyncio

import psycopg
import pytest

from app.admin.applications import ApplicationRepository
from app.admin.repository import AdminRepository
from app.cli import connection_factory
from app.core.config import Settings
from app.maintenance import cleanup
from tests.integration import (
    DOMAIN,
    acting_admin,
    csrf_headers,
    db,
    fixture_db,
    login,
    make_streamer,
    make_user,
    new_browser,
    requires_db,
)

pytestmark = requires_db
REFUSED = psycopg.errors.InsufficientPrivilege
GENERAL = ("hyperchat_app", "hyperchat_worker", "hyperchat_readonly")
OTHERS = ("hyperchat_lifecycle", "hyperchat_stepup")
SECRETS = {"users": "password_hash", "sessions": "csrf_token_hash", "user_invites": "token_hash",
           "password_reset_tokens": "token_hash", "user_email_tokens": "token_hash",
           "user_identities": "provider_subject"}
LATER = "now() + interval '1 day'"


@pytest.fixture
def victim(env) -> dict:  # env removes every synthetic row before and after the test
    """An ordinary creator with one row in every sign-in table, and another account."""
    uid = make_user("signin-victim" + DOMAIN)
    ids = {"user": uid, "other": make_user("signin-other" + DOMAIN), "creator": make_streamer("authtest-signin", uid)}
    with fixture_db() as conn:
        for name, sql in {
            "session": "INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, "
                       f"absolute_expires_at) VALUES (%s, 'signin-s', 'x', {LATER}, {LATER})",
            "reset": "INSERT INTO public.password_reset_tokens (user_id, token_hash, expires_at) "
                     f"VALUES (%s, 'signin-r', {LATER})",
            "email": "INSERT INTO public.user_email_tokens (user_id, token_hash, expires_at) "
                     f"VALUES (%s, repeat('e', 64), {LATER})",
            "identity": "INSERT INTO public.user_identities (user_id, provider, provider_subject) "
                        "VALUES (%s, 'google', 'signin-sub')",
        }.items():
            ids[name] = conn.execute(sql + " RETURNING id::text", (uid,)).fetchone()[0]
        ids["invite"] = conn.execute("INSERT INTO public.user_invites (email, role, token_hash, expires_at) VALUES "
                                     f"(%s, 'streamer', 'signin-i', {LATER}) RETURNING id::text",
                                     ("signin-invitee" + DOMAIN,)).fetchone()[0]
    return ids


@pytest.mark.parametrize("role", GENERAL + OTHERS)
@pytest.mark.parametrize("table", SECRETS)
def test_no_other_role_reads_a_sign_in_secret(victim, role, table):
    with db(role) as conn:
        for sql in (f"SELECT {SECRETS[table]} FROM public.{table}", f"SELECT * FROM public.{table}",
                    f"SELECT 1 FROM public.{table} WHERE {SECRETS[table]} IS NOT NULL",  # nor by guessing
                    f"COPY public.{table} TO STDOUT"):
            with pytest.raises(REFUSED):
                if sql.startswith("COPY"):
                    with conn.cursor().copy(sql) as copy:
                        list(copy)
                else:
                    conn.execute(sql)


@pytest.mark.parametrize("role", GENERAL + OTHERS)
def test_no_other_role_writes_sign_in_data(victim, role):
    user, other = victim["user"], victim["other"]
    writes = [
        ("UPDATE public.users SET password_hash = 'x' WHERE id = %s", (user,)),
        ("UPDATE public.users SET email = 'thief@evil.invalid' WHERE id = %s", (user,)),
        ("UPDATE public.users SET streamer_id = %s WHERE id = %s", (victim["creator"], other)),
        ("UPDATE public.users SET is_active = false WHERE id = %s", (user,)),
        ("INSERT INTO public.users (email, role) VALUES (%s, 'streamer')", ("signin-new" + DOMAIN,)),
        ("DELETE FROM public.users WHERE id = %s", (user,)),
        ("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, absolute_expires_at) "
         f"VALUES (%s, 'forged', 'x', {LATER}, {LATER})", (user,)),
        ("UPDATE public.sessions SET token_hash = 'forged' WHERE id = %s", (victim["session"],)),
        ("UPDATE public.sessions SET user_id = %s WHERE id = %s", (other, victim["session"])),
        (f"UPDATE public.sessions SET absolute_expires_at = {LATER} WHERE id = %s", (victim["session"],)),
        (f"INSERT INTO public.password_reset_tokens (user_id, token_hash, expires_at) VALUES (%s, 'forged', {LATER})",
         (user,)),
        ("UPDATE public.password_reset_tokens SET token_hash = 'forged' WHERE id = %s", (victim["reset"],)),
        ("INSERT INTO public.user_email_tokens (user_id, token_hash, expires_at) "
         f"VALUES (%s, repeat('f', 64), {LATER})", (user,)),
        ("UPDATE public.user_email_tokens SET used_at = NULL WHERE id = %s", (victim["email"],)),
        ("INSERT INTO public.user_identities (user_id, provider, provider_subject) VALUES (%s, 'google', 'thief')",
         (user,)),
        ("UPDATE public.user_identities SET provider_subject = 'thief' WHERE id = %s", (victim["identity"],)),
        ("DELETE FROM public.user_identities WHERE id = %s", (victim["identity"],)),
        (f"INSERT INTO public.user_invites (email, role, token_hash, expires_at) VALUES (%s, 'streamer', 'f', {LATER})",
         ("signin-thief" + DOMAIN,)),
        ("UPDATE public.user_invites SET token_hash = 'forged' WHERE id = %s", (victim["invite"],)),
        ("UPDATE public.user_invites SET email = 'thief@evil.invalid' WHERE id = %s", (victim["invite"],)),
    ]
    with db(role) as conn:
        conn.execute("SET default_transaction_read_only = off")  # the missing right refuses, not readonly's default
        for sql, args in writes:
            with pytest.raises(REFUSED, match="permission denied"):
                conn.execute(sql, args)


def test_only_the_authentication_role_changes_a_creators_owner(victim):
    change = "UPDATE public.streamers SET user_id = %s WHERE id = %s"
    args = (victim["other"], victim["creator"])
    for role in ("hyperchat_app", "hyperchat_worker"):  # the two that may update a creator's other columns
        with db(role) as conn:
            for value in (victim["other"], None):
                with pytest.raises(REFUSED, match="owner is changed only by the authentication role"):
                    conn.execute(change, (value, victim["creator"]))
            conn.execute("UPDATE public.streamers SET streamer_name = 'Renamed', user_id = user_id WHERE id = %s",
                         (victim["creator"],))  # an ordinary edit that names the column without changing it
    for role in ("hyperchat_readonly", *OTHERS):
        with db(role) as conn:
            conn.execute("SET default_transaction_read_only = off")  # the missing right refuses, not readonly's default
            with pytest.raises(REFUSED, match="permission denied"):
                conn.execute(change, args)
    with db("hyperchat_auth") as conn:
        assert conn.execute(change, args).rowcount == 1


def test_a_definer_function_called_by_the_general_role_does_not_open_the_owner_column(victim):
    """The guard asks the session's role: inside a SECURITY DEFINER function current_user is the owner."""
    fn = "public.hc_test_set_owner(uuid, uuid)"
    try:
        with fixture_db() as conn:
            conn.execute(f"CREATE FUNCTION {fn} RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = "
                         "pg_catalog AS 'UPDATE public.streamers SET user_id = $1 WHERE id = $2'")
            conn.execute(f"GRANT EXECUTE ON FUNCTION {fn} TO hyperchat_app")
        with db() as conn, pytest.raises(REFUSED, match="authentication role"):
            conn.execute("SELECT public.hc_test_set_owner(%s, %s)", (victim["other"], victim["creator"]))
    finally:
        with fixture_db() as conn:
            conn.execute(f"DROP FUNCTION IF EXISTS {fn}")


def test_the_general_role_keeps_what_the_api_does_with_it(app, victim):
    b = new_browser(app)
    r = login(b, "signin-victim" + DOMAIN)
    assert b.get("/api/v1/auth/session").json()["user"]["email"] == "signin-victim" + DOMAIN
    with fixture_db() as conn:  # last use long ago: the next request writes last_seen_at and the idle limit
        conn.execute("UPDATE public.sessions SET last_seen_at = now() - interval '1 hour' WHERE user_id = %s",
                     (victim["user"],))
    assert b.get("/api/v1/auth/session").status_code == 200
    with db() as conn:  # and OBS reads a session's age (its migration 0121)
        assert conn.execute("SELECT bool_or(last_seen_at > now() - interval '1 minute'), max(created_at) IS NOT NULL "
                            "FROM public.sessions WHERE user_id = %s", (victim["user"],)).fetchone() == (True, True)
    assert b.post("/api/v1/auth/logout", headers=csrf_headers(r)).status_code == 200
    assert b.get("/api/v1/auth/session").status_code == 401
    for dry_run in (True, False):  # the daily cleanup reads and deletes on this role
        asyncio.run(cleanup(connection_factory(Settings()), dry_run=dry_run))


def test_expired_links_are_purged_without_a_right_on_them(victim):
    """The daily cleanup's two functions: only links that expired more than a day ago, and only hyperchat_app."""
    with fixture_db() as conn:
        for n, age in ((1, "2 days"), (2, "1 hour")):  # one to delete, one expired but young
            conn.execute("INSERT INTO public.password_reset_tokens (user_id, token_hash, created_at, expires_at) VALUES "
                         f"(%s, %s, now() - interval '3 days', now() - interval '{age}')",
                         (victim["user"], f"signin-p{n}"))
            conn.execute("INSERT INTO public.user_email_tokens (user_id, token_hash, created_at, expires_at) VALUES "
                         f"(%s, repeat(%s, 64), now() - interval '3 days', now() - interval '{age}')",
                         (victim["user"], str(n)))
    for table in ("password_reset_tokens", "user_email_tokens"):
        with fixture_db() as conn:
            before = conn.execute(f"SELECT count(*) FROM public.{table}").fetchone()[0]
            due = conn.execute(f"SELECT count(*) FROM public.{table} WHERE expires_at < now() - interval '1 day'"
                               ).fetchone()[0]
        assert due >= 1
        with db() as conn:
            for sql in (f"SELECT expires_at FROM public.{table}", f"DELETE FROM public.{table}"):
                with pytest.raises(REFUSED, match="permission denied"):
                    conn.execute(sql)
            assert conn.execute(f"SELECT public.{table}_purge(true)").fetchone()[0] == due
            assert conn.execute(f"SELECT public.{table}_purge(false)").fetchone()[0] == due
            assert conn.execute(f"SELECT public.{table}_purge(false)").fetchone()[0] == 0
        with fixture_db() as conn:
            assert conn.execute(f"SELECT count(*), count(*) FILTER (WHERE user_id = %s) FROM public.{table}",
                                (victim["user"],)).fetchone() == (before - due, 2)  # the open one and the young one
        for role in ("hyperchat_worker", "hyperchat_readonly", "hyperchat_auth", *OTHERS):
            with db(role) as conn, pytest.raises(REFUSED):
                conn.execute(f"SELECT public.{table}_purge(false)")


def test_the_moved_operations_run_as_the_authentication_role(env, victim):
    """Owner transfer, first owner and an application's invitation, with the rights 0118 gives and no others."""
    general, auth = connection_factory(Settings()), connection_factory(Settings(), role="auth")
    by = acting_admin()
    admin = AdminRepository(general, auth_factory=auth)
    result, _, counts = asyncio.run(admin.transfer_owner(by, victim["creator"], victim["other"], victim["user"]))
    assert result == "ok" and counts["sessions_revoked"] == 1 and counts["previous_owner_id"] == victim["user"]
    unclaimed, applied = make_streamer("authtest-signin-free"), make_streamer("authtest-signin-app")
    assert asyncio.run(admin.assign_owner(by, unclaimed, victim["user"]))[0] == "ok"
    with fixture_db() as conn:
        assert conn.execute("SELECT user_id::text FROM public.streamers WHERE id IN (%s, %s) ORDER BY streamer_slug",
                            (victim["creator"], unclaimed)).fetchall() == [(victim["other"],), (victim["user"],)]
        signup = conn.execute("INSERT INTO public.user_signups (name, email, mobile_number) VALUES "
                              "('S', %s, '+91 90000 00009') RETURNING id::text",
                              ("signin-applicant" + DOMAIN,)).fetchone()[0]
        conn.execute("UPDATE public.user_signups SET review_status = 'approved', streamer_id = %s WHERE id = %s",
                     (applied, signup))
    result, invite = asyncio.run(ApplicationRepository(general, auth_factory=auth).issue_invite(
        signup, by.user.id, "0" * 64, 7))
    assert result == "ok"
    with fixture_db() as conn:
        assert conn.execute("SELECT invite_id::text FROM public.user_signups WHERE id = %s",
                            (signup,)).fetchone()[0] == invite["id"]
    # and nothing more: no other column of an application, no reading of its events, no OBS token hash
    with db("hyperchat_auth") as conn:
        for sql in ("UPDATE public.user_signups SET review_status = 'approved'", "SELECT 1 FROM public.application_events",
                    "UPDATE public.application_events SET note = 'x'", "DELETE FROM public.application_events",
                    "SELECT token_hash FROM public.obs_tokens", "UPDATE public.obs_tokens SET is_active = true",
                    "UPDATE public.streamers SET streamer_name = 'x'"):
            with pytest.raises(REFUSED):
                conn.execute(sql)
