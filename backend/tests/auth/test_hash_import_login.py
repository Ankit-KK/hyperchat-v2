"""D1 phase 2 end to end: a bcrypt hash imported by database/etl/auth_hash_import.py (synthetic, GoTrue-style $2a$)
signs in through the real API on the migrated schema and is upgraded to Argon2id. Migration 0051 (owner "Verify on
first sign-in"): the imported account's first right-password sign-in sends a verification link instead of a session;
after the link, the next sign-in proceeds. No Supabase involved: the source side is an in-memory synthetic account."""

import hashlib
import sys
import uuid
from pathlib import Path

import bcrypt
import psycopg
import pytest

from app.auth import passwords

from tests.integration import DOMAIN, PASSWORD, PG_HOST, fixture_db, requires_db, target
from tests.integration import login as _login
from tests.integration import make_user as _user
from tests.integration import new_browser as _new_client

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "database"))
from etl import auth_hash_import as imp  # noqa: E402

pytestmark = requires_db


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def test_imported_supabase_hash_signs_in_and_is_upgraded(app):
    email = "imported-hash" + DOMAIN
    uid, legacy = _user(email, password=None), str(uuid.uuid4())
    with fixture_db() as conn:
        conn.execute("UPDATE public.users SET legacy_supabase_user_id = %s WHERE id = %s", (legacy, uid))
    gotrue_hash = "$2a$" + bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()[4:]
    source = [imp.Source(legacy, _digest(email), _digest(email.lower()), gotrue_hash, True, False, False)]
    assert _login(app, email).status_code == 401  # no password yet

    name, port = target()
    with psycopg.connect(f"host={PG_HOST} port={port} dbname={name} user=hyperchat_auth") as conn:
        p = imp.plan(source, imp.read_targets(conn))
        conn.rollback()
        assert p.counts["eligible"] == 1 and not p.blocked
        p.fingerprint = _digest("synthetic source snapshot")  # read_plan sets it from the real source
        run_id = str(uuid.uuid4())
        assert imp.apply(conn, p, run_id=run_id) == 1  # the tool's own role on the migrated schema

    wrong = _login(_new_client(app), email, "wrong-password")
    assert wrong.status_code == 401 and "code" not in wrong.json()  # nothing is sent without the right password
    first = _login(_new_client(app), email)  # 0051: an imported, unverified account proves its address first
    assert (first.status_code, first.json()["code"]) == (403, "email_verification_sent")
    assert "set-cookie" not in first.headers  # no session
    with fixture_db() as conn:  # no session, so no rehash yet: the imported hash is untouched
        assert conn.execute("SELECT password_hash FROM public.users WHERE id = %s", (uid,)).fetchone()[0] == gotrue_hash
    mail = app.app_state.auth.sender.sent[-1]
    assert (mail.template, mail.to) == ("verify-email", email)
    verified_link = app.post("/api/v1/auth/email/verify", json={"token": app.app_state.auth.sender.last_token()})
    assert verified_link.status_code == 200
    assert _login(_new_client(app), email).status_code == 200
    with fixture_db() as conn:
        stored, verified, via = conn.execute("SELECT password_hash, email_verified_at, email_verified_via "
                                             "FROM public.users WHERE id = %s", (uid,)).fetchone()
    assert stored.startswith("$argon2id$") and verified is not None and via == "link"  # upgraded on sign-in
    with fixture_db() as conn:  # the ledger still tells this run's hash from the upgraded one: a rollback leaves it alone
        recorded, now = conn.execute(
            "SELECT l.hash_sha256, encode(sha256(convert_to(u.password_hash, 'UTF8')), 'hex') FROM "
            "public.d1_hash_import_ledger l JOIN public.users u ON u.id = l.user_id WHERE l.run_id = %s",
            (run_id,)).fetchone()
    assert recorded == _digest(gotrue_hash) and now != recorded
    assert _login(_new_client(app), email).status_code == 200


def test_the_import_never_writes_an_administrators_hash(app):
    """Its role, hyperchat_auth, may write an administrator's row (their own reset needs it), so the tool refuses:
    in the plan, under the row lock, and in the UPDATE."""
    legacy, hashed = str(uuid.uuid4()), "$2a$04$" + "a" * 53
    uid = _user("import-admin" + DOMAIN, role="admin", password=None)
    with fixture_db() as conn:
        conn.execute("UPDATE public.users SET legacy_supabase_user_id = %s WHERE id = %s", (legacy, uid))
    email = "import-admin" + DOMAIN
    source = [imp.Source(legacy, _digest(email), _digest(email.lower()), hashed, True, False, False)]
    name, port = target()
    with psycopg.connect(f"host={PG_HOST} port={port} dbname={name} user=hyperchat_auth") as conn:
        p = imp.plan(source, imp.read_targets(conn))
        conn.rollback()
        assert (p.counts["target_admin_account"], p.counts["eligible"], p.updates) == (1, 0, [])
        p.fingerprint = _digest("synthetic source snapshot")
        p.updates.append(imp.Update(uid, legacy, _digest(email), hashed))  # promoted since, or a planning mistake
        with pytest.raises(imp.Refused, match="target changed since the plan"):
            imp.apply(conn, p)
        with conn.cursor() as cur:
            assert imp._write(cur, p.updates[0]) == 0
        conn.rollback()
    with fixture_db() as conn:
        assert conn.execute("SELECT password_hash, (SELECT count(*) FROM public.d1_hash_import_ledger WHERE user_id = "
                            "u.id) FROM public.users u WHERE id = %s", (uid,)).fetchone() == (None, 0)


def test_an_unexpectedly_expensive_bcrypt_hash_fails_sign_in_without_bcrypt_work(app, monkeypatch):
    """A hash above MAX_BCRYPT_COST (however it got into the table) is refused with the generic 401 after one dummy
    Argon2 check; bcrypt.checkpw is never called, so it cannot tie up the hashing threads."""
    cheap = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()
    _user("expensive-hash" + DOMAIN, hashed="$2a$31$" + cheap[7:])
    calls = []
    monkeypatch.setattr(passwords.bcrypt, "checkpw", lambda *a: calls.append(1) or True)
    r = _login(_new_client(app), "expensive-hash" + DOMAIN)
    assert r.status_code == 401 and calls == []
    with fixture_db() as conn:
        stored = conn.execute("SELECT password_hash FROM public.users WHERE email = %s",
                              ("expensive-hash" + DOMAIN,)).fetchone()[0]
    assert stored.startswith("$2a$31$")  # nothing rewritten
