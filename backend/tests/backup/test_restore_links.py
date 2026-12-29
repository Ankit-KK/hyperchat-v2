"""After a restore no emailed link of the backup works (app.backup.links), and who may do what can be compared
(app.backup.rights). Both at an older migration and at the newest one."""

import json
import os
import re
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from app.backup import links, rights, sessions
from app.onboarding.auto_invite import DELAYS, MAX_ATTEMPTS, PICK, WINDOW
from tests.backup.test_backup_schemas import _migrate
from tests.backup.test_restore_databases import only
from tests.integration import PG_HOST, requires_db, target

pytestmark = requires_db
# Every other table with the hash of a token or key, and why the links step leaves it alone.
OTHER_TOKENS = {
    "sessions": "app.backup.sessions", "agency_sessions": "app.backup.sessions", "obs_tokens": "app.backup.obs_links",
    "partner_api_keys": "not a link: compared by app.backup.rights, revoked by hand",
    "api_keys": "no code reads it", "donations": "a donor's own donation: its status; nothing reads the upload one", "donation_intents": "its status",
    "agency_signup_context": "points at an agency invitation, which is ended",
    **dict.fromkeys(("kyc_provider_config", "kyc_provider_accounts", "payment_webhook_secrets", "stripe_webhook_secrets"),
                    "a provider signs its messages with it: changed at the provider"),
}


def token() -> str:
    return secrets.token_hex(32)


@contextmanager
def disposable(revision: str | None = None, *, copy_of: str = "template1"):
    """(name, dsn) of a new database at that migration (None: as it was copied), dropped afterwards."""
    name = f"hc_restorecheck_{secrets.token_hex(6)}"
    user = os.environ.get("PGUSER", "postgres")
    with psycopg.connect(host=PG_HOST, port=target()[1], user=user, dbname="postgres", autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}" OWNER hyperchat_owner TEMPLATE "{copy_of}"')
        try:
            if revision:
                _migrate(name, revision)
            yield name, f"host={PG_HOST} port={target()[1]} user={user} dbname={name}"
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(scope="module", params=["0096", "head"])
def restored(request):
    with disposable(request.param) as made:
        yield made


@pytest.fixture
def conn(restored):
    with psycopg.connect(restored[1], autocommit=True) as c:
        yield c


def one(conn, sql, *args) -> str:
    return conn.execute(sql + " RETURNING id::text", args).fetchone()[0]


def people(conn) -> dict:
    """An account, an administrator, a creator, an agency with its owner, all new."""
    tag = secrets.token_hex(5)
    user = one(conn, "INSERT INTO public.users (email, role) VALUES (%s, 'streamer')", f"u-{tag}@links.invalid")
    admin = one(conn, "INSERT INTO public.users (email, role) VALUES (%s, 'admin')", f"a-{tag}@links.invalid")
    creator = one(conn, "INSERT INTO public.streamers (streamer_slug, streamer_name, user_id) VALUES (%s, 'Name-Marker', %s)",
                  f"links-{tag}", user)
    agency = one(conn, "INSERT INTO public.agencies (name, country_code) VALUES ('Name-Marker', 'IN')")
    account = one(conn, "INSERT INTO public.agency_accounts (agency_id, email, password_hash) VALUES (%s, %s, %s)",
                  agency, f"o-{tag}@links.invalid", "hash-marker" * 3)
    return {"tag": tag, "user": user, "admin": admin, "creator": creator, "agency": agency, "account": account}


def one_open_link_of_each_kind(conn) -> None:
    p, hour = people(conn), "now() + interval '1 hour'"
    applicant = one(conn, "INSERT INTO public.user_signups (name, email, mobile_number, email_confirmed_at) "
                          "VALUES ('N', %s, '9000000000', NULL)", f"s-{p['tag']}@links.invalid")
    for table, column, owner in (("password_reset_tokens", "user_id", p["user"]), ("user_email_tokens", "user_id", p["user"]),
                                 ("signup_confirm_tokens", "signup_id", applicant),
                                 ("agency_password_reset_tokens", "account_id", p["account"])):
        one(conn, f"INSERT INTO public.{table} ({column}, token_hash, expires_at) VALUES (%s, %s, {hour})", owner, token())
    one(conn, f"INSERT INTO public.user_invites (email, role, token_hash, expires_at) VALUES (%s, 'admin', %s, {hour})",
        f"i-{p['tag']}@links.invalid", token())
    one(conn, f"INSERT INTO public.agency_owner_invites (agency_id, email, token_hash, expires_at) VALUES (%s, %s, %s, {hour})",
        p["agency"], f"w-{p['tag']}@links.invalid", token())
    one(conn, "INSERT INTO public.agency_invitations (agency_id, email, token_hash, created_by, expires_at) "
              f"VALUES (%s, %s, %s, %s, {hour})", p["agency"], f"c-{p['tag']}@links.invalid", token(), p["account"])


def rows(conn) -> dict:
    return {t: conn.execute(f"SELECT to_jsonb(t)::text FROM public.{t} t ORDER BY id").fetchall() for t in links.LINKS}


def messages(conn) -> dict:
    """Everything that is waiting to be sent, or could cause a message."""
    tables = [t for t in ("jobs", "system_alerts", "realtime_outbox", "moderator_notifications", "email_deliveries")
              if conn.execute("SELECT to_regclass(%s)", (f"public.{t}",)).fetchone()[0]]
    assert "jobs" in tables
    return {t: conn.execute(f"SELECT count(*) FROM public.{t}").fetchone()[0] for t in tables}


def test_every_kind_of_link_is_ended_once_and_nothing_is_sent(restored, conn, monkeypatch, capsys):
    name, dsn = restored
    args = ["--dsn", dsn, "--confirm-database", name]
    links.run(conn, check_only=False)
    one_open_link_of_each_kind(conn)
    each, before, waiting = dict.fromkeys(links.LINKS, 1), rows(conn), messages(conn)

    def step(*extra) -> tuple[int, dict]:
        code = links.main([*args, *extra])
        return code, json.loads(capsys.readouterr().out)

    assert links.main(["--dsn", dsn, "--confirm-database", "another"]) == 2
    with monkeypatch.context() as second:  # the test server's own database belongs to the environment and is open
        only(second, name, target()[0])
        assert links.main(args) == 2
    out, err = capsys.readouterr()
    assert out == "" and "not the connected database" in err and f"{target()[0]} (oid " in err and rows(conn) == before

    only(monkeypatch)  # from here on the restored database is the only open one
    code, said = step("--check-only")
    assert code == 1 and said["still_open"] == each and said["ended"] == {} and rows(conn) == before
    code, said = step()
    assert code == 0 and said["ended"] == each and said["still_open"] == dict.fromkeys(links.LINKS, 0)
    assert said["absent"] == {} and said["database"] == sessions.identity(conn) and said["database"]["name"] == name
    ended = rows(conn)
    code, said = step()
    assert code == 0 and said["ended"] == dict.fromkeys(links.LINKS, 0) and rows(conn) == ended
    assert step("--check-only")[0] == 0 and messages(conn) == waiting


def test_a_link_whose_time_has_run_out_is_ended_and_a_used_one_is_left_alone(conn):
    links.run(conn, check_only=False)
    user = people(conn)["user"]
    add = "INSERT INTO public.password_reset_tokens (user_id, token_hash, expires_at, used_at) VALUES (%s, %s, %s, %s)"
    past = datetime.now(UTC) - timedelta(days=1)
    one(conn, add, user, token(), past, None)
    used = one(conn, add, user, token(), past, past)
    assert links.run(conn, check_only=False)["ended"]["password_reset_tokens"] == 1
    assert conn.execute("SELECT used_at FROM public.password_reset_tokens WHERE id = %s", (used,)).fetchone()[0] == past


def test_ending_an_automatic_invitation_does_not_make_the_worker_send_another(conn):
    links.run(conn, check_only=False)
    p = people(conn)
    conn.execute("UPDATE public.streamers SET user_id = NULL WHERE id = %s", (p["creator"],))
    email = f"auto-{p['tag']}@links.invalid"
    signup = one(conn, "INSERT INTO public.user_signups (name, email, mobile_number) VALUES ('N', %s, '9000000000')", email)
    conn.execute("UPDATE public.user_signups SET email_confirmed_at = now() - interval '3 days', review_status = 'approved', "
                 "reviewed_at = now() - interval '2 days', streamer_id = %s WHERE id = %s", (p["creator"], signup))
    one(conn, "INSERT INTO public.user_invites (email, role, streamer_id, token_hash, expires_at, signup_id) "
              "VALUES (%s, 'streamer', %s, %s, now() + interval '5 days', %s)", email, p["creator"], token(), signup)
    event = "INSERT INTO public.application_events (signup_id, action, note, created_at) VALUES (%s, %s, %s, now() - interval '1 day')"
    one(conn, event, signup, "invite", "auto")
    worker = {"id": signup, "since": datetime.now(UTC) - WINDOW, "window_days": WINDOW.days, "max_attempts": MAX_ATTEMPTS,
              "delays": list(DELAYS)}
    assert links.run(conn, check_only=False)["ended"]["user_invites"] == 1
    assert conn.execute(PICK, worker).fetchone() is None
    one(conn, event, signup, "note", "auto:failed:transient")  # the control: a failed delivery is what makes it due
    assert conn.execute(PICK, worker).fetchone()[0] == signup


def test_a_missing_table_is_accepted_only_from_a_set_that_is_older_than_it(conn):
    one_open_link_of_each_kind(conn)
    with conn.transaction(force_rollback=True):
        for table in ("agency_password_reset_tokens", "agency_invitations", "agency_owner_invites"):
            conn.execute(f"DROP TABLE public.{table} CASCADE")
        still = {t: conn.execute(f"SELECT to_jsonb(t)::text FROM public.{t} t ORDER BY id").fetchall()
                 for t in ("user_invites", "password_reset_tokens")}
        for number in (None, "0064"):  # no number; one that should have two of the three
            conn.execute("DELETE FROM public.alembic_version")
            if number:
                conn.execute("INSERT INTO public.alembic_version VALUES (%s)", (number,))
            for read_only in (True, False):
                with pytest.raises(sessions.NotRestored, match="agency_owner_invites" if number else "no migration number") as why:
                    links.run(conn, check_only=read_only)
            assert "agency_password_reset_tokens" not in str(why.value)
            for table, was in still.items():
                assert conn.execute(f"SELECT to_jsonb(t)::text FROM public.{table} t ORDER BY id").fetchall() == was
        conn.execute("UPDATE public.alembic_version SET version_num = '0062'")
        done = links.run(conn, check_only=False)
        assert done["absent"] == {"agency_owner_invites": "0063", "agency_invitations": "0064",
                                  "agency_password_reset_tokens": "0079"}
        assert set(done["still_open"]) == set(links.LINKS) - set(done["absent"]) and not any(done["still_open"].values())


def test_every_table_with_a_token_is_either_ended_or_named_here(conn):
    """A new table with a token must be added to app.backup.links, or to OTHER_TOKENS with its reason."""
    found = {r[0] for r in conn.execute(
        "SELECT DISTINCT c.table_name FROM information_schema.columns c JOIN information_schema.tables t "
        "USING (table_schema, table_name) WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE' "
        "AND c.column_name ~ '((token|key|link|code|nonce|invite|invitation|otp|secret)_(hash|digest|sha256)|(^|_)(token|secret))$'")}
    assert found == set(links.LINKS) | set(OTHER_TOKENS)


def test_only_the_named_partner_keys_are_ended(restored, conn, monkeypatch, capsys):
    name, dsn = restored
    args = ["--dsn", dsn, "--confirm-database", name]
    only(monkeypatch)
    links.run(conn, check_only=False)
    conn.execute("UPDATE public.partner_api_keys SET revoked = true")
    back, second, valid = (one(conn, "INSERT INTO public.partner_api_keys (partner_slug, key_hash, key_prefix) "
                                     "VALUES (%s, %s, 'p')", f"p{i}", token()) for i in range(3))

    def state() -> dict:
        return dict(conn.execute("SELECT id::text, to_jsonb(k)::text FROM public.partner_api_keys k").fetchall())

    def step(*extra) -> tuple[int, dict]:
        code = links.main([*args, *extra])
        return code, json.loads(capsys.readouterr().out)["partner_keys"]

    before, both = state(), ["--partner-key", back, "--partner-key", second]
    assert step() == (0, {"named": 0, "ended": 0, "still_working": 0, "working_not_named": 3}) and state() == before
    assert step("--check-only", *both) == (1, {"named": 2, "ended": 0, "still_working": 2, "working_not_named": 1})
    one_open_link_of_each_kind(conn)  # an unknown id: nothing at all is changed, the links neither
    open_links = rows(conn)
    unknown = "00000000-0000-4000-8000-000000000000"
    assert links.main([*args, *both, "--partner-key", unknown]) == 2
    out, err = capsys.readouterr()
    assert out == "" and f"no partner key {unknown}" in err and state() == before and rows(conn) == open_links

    assert step(*both, "--partner-key", back) == (0, {"named": 2, "ended": 2, "still_working": 0, "working_not_named": 1})
    after = state()
    assert after[valid] == before[valid]
    assert {r[0] for r in conn.execute("SELECT id::text FROM public.partner_api_keys WHERE NOT revoked")} == {valid}
    assert step(*both) == (0, {"named": 2, "ended": 0, "still_working": 0, "working_not_named": 1}) and state() == after


def test_the_rights_listing_shows_each_change_and_no_personal_data(restored, conn, capsys):
    name, dsn = restored
    p, other, args = people(conn), people(conn), ["--dsn", dsn, "--confirm-database", name]
    key = one(conn, "INSERT INTO public.partner_api_keys (partner_slug, key_hash, key_prefix) VALUES ('clipshort', %s, 'key-marker')",
              token())
    google = one(conn, "INSERT INTO public.user_identities (user_id, provider, provider_subject, email) "
                       "VALUES (%s, 'google', %s, 'g@links.invalid')", p["user"], f"subject-marker-{p['tag']}")
    passkey = one(conn, "INSERT INTO public.webauthn_credentials (user_id, credential_id, public_key, fingerprint) "
                        "VALUES (%s, %s, %s, %s)", p["admin"], secrets.token_bytes(32), secrets.token_bytes(77),
                  "-".join("".join(secrets.choice("ABCDEFGHJKMNPQRSTVWXYZ234567") for _ in range(4)) for _ in range(5)))
    signup = one(conn, "INSERT INTO public.user_signups (name, email, mobile_number) VALUES ('Name-Marker', %s, '9000000000')",
                 f"f-{p['tag']}@links.invalid")
    invitation = one(conn, "INSERT INTO public.agency_invitations (agency_id, email, token_hash, created_by, expires_at) "
                           "VALUES (%s, %s, %s, %s, now() + interval '1 hour')",
                     p["agency"], f"f-{p['tag']}@links.invalid", token(), p["account"])
    partnership = one(conn, "INSERT INTO public.agency_affiliations (agency_id, invitation_id, signup_id, state, match_result, "
                            "agreement_version, agreement_sha256) VALUES (%s, %s, %s, 'needs_admin_review', 'ambiguous', 'v1', %s)",
                      p["agency"], invitation, signup, token())
    moderator = one(conn, "INSERT INTO public.streamers_moderators (streamer_id, mod_name, telegram_user_id) "
                          "VALUES (%s, 'Name-Marker', '7700112233')", p["creator"])
    donor = one(conn, "INSERT INTO public.banned_donors (streamer_id, donor_name, reason) VALUES (%s, 'Name-Marker', 'x')",
                p["creator"])
    check = one(conn, "INSERT INTO public.kyc_sessions (user_id, vendor_data, session_id, workflow_id, environment, "
                      "provider_status) VALUES (%s, %s, gen_random_uuid(), gen_random_uuid(), 'sandbox', 'Declined')",
                p["user"], p["user"])

    def read() -> str:
        assert rights.main(args) == 0  # another database of the environment is open: this one only reads
        return capsys.readouterr().out

    before = read()
    assert before == read()  # the same state is the same text
    said = json.loads(before)
    assert set(said) == {"database", "absent", *rights.RIGHTS} and said["absent"] == {}
    assert said["database"] == sessions.identity(conn)
    assert not re.search(r"marker|@|7700112233|\b[0-9a-f]{64}\b", before, re.I)
    assert {"id": check, "user_id": p["user"], "environment": "sandbox", "provider_status": "Declined", "approved_at": None,
            "adverse_at": None} in said["identity_checks"]
    assert {"id": p["creator"], "owner": p["user"], "status": "pending"} in said["creators"]
    assert {"id": key, "partner_slug": "clipshort", "revoked": False} in said["partner_keys"]  # which partner a key is for
    assert {"id": passkey, "user_id": p["admin"], "status": "pending"} in said["passkeys"]

    for sql, row in ((f"UPDATE public.users SET is_active = false WHERE id = '{p['admin']}'", p["admin"]),
                     (f"UPDATE public.partner_api_keys SET revoked = true WHERE id = '{key}'", key),
                     (f"UPDATE public.user_identities SET user_id = '{other['user']}' WHERE id = '{google}'", google),
                     ("SET ROLE hyperchat_owner; UPDATE public.webauthn_credentials SET status = 'revoked', revoked_at = now(), revoked_by = 'x', "
                      f"revoke_reason = 'x' WHERE id = '{passkey}'; RESET ROLE", passkey),
                     (f"UPDATE public.agency_accounts SET is_active = false WHERE id = '{p['account']}'", p["account"]),
                     (f"UPDATE public.agency_affiliations SET state = 'pending_identity' WHERE id = '{partnership}'", partnership),
                     (f"UPDATE public.streamers SET user_id = NULL WHERE id = '{p['creator']}'", p["creator"]),
                     (f"UPDATE public.streamers SET text_approval_required = NOT text_approval_required WHERE id = '{p['creator']}'",
                      p["creator"]),
                     (f"UPDATE public.agencies SET status = 'closed' WHERE id = '{p['agency']}'", p["agency"]),
                     (f"UPDATE public.streamers_moderators SET can_ban = true WHERE id = '{moderator}'", moderator),
                     (f"UPDATE public.banned_donors SET is_active = false WHERE id = '{donor}'", donor)):
        conn.execute(sql)
        now = read()
        changed = [new for old, new in zip(before.splitlines(), now.splitlines(), strict=True) if old != new]
        assert len(changed) == 1 and f'"id": "{row}"' in changed[0], sql
        before = now


def test_the_rights_listing_only_reads_and_refuses_what_it_cannot_prove(restored, conn, capsys, monkeypatch):
    name, dsn = restored
    assert rights.main(["--dsn", dsn, "--confirm-database", "another"]) == 2
    with monkeypatch.context() as patch:
        patch.setitem(rights.RIGHTS, "accounts", ("users", "0002", "id::text, no_such_column"))  # as before 0046
        assert rights.main(["--dsn", dsn, "--confirm-database", name]) == 2
    out, err = capsys.readouterr()
    assert out == "" and "not the connected database" in err and "UndefinedColumn" in err
    with monkeypatch.context() as patch:
        patch.setattr(rights, "listing", lambda c: c.execute("DELETE FROM public.reviews"))
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            rights.main(["--dsn", dsn, "--confirm-database", name])
    with conn.transaction(force_rollback=True):
        conn.execute("DROP TABLE public.agencies CASCADE")
        with pytest.raises(sessions.NotRestored, match="no table public.agencies"):
            rights.listing(conn)
        conn.execute("UPDATE public.alembic_version SET version_num = '0061'")
        found = rights.listing(conn)
        assert found["absent"] == {"agencies": "0062"} and "agencies" not in found
