"""Partner Program (migration 0079): the agency owner password reset. Single use, short-lived hashed links, no account
enumeration, rate limits, every agency session revoked, and no crossing with the creator reset in either direction.
Real app, scratch database, synthetic rows; emails are captured, never sent."""

import logging

import pytest

from app.auth.passwords import verify_password
from tests.agency.test_agency_portal_db import AGENCY, PARTNERS, owner, portal  # noqa: F401 - portal is a fixture
from tests.integration import DOMAIN, PASSWORD, LogCapture, fixture_db, login, make_user, new_browser, requires_db

pytestmark = requires_db
FORGOT, RESET = "/api/v1/agency/auth/password/forgot", "/api/v1/agency/auth/password/reset"
GENERIC = {"message": "If an agency account exists for this email, a reset link has been sent."}
NEW_PASSWORD = "Agency-New-Pass-79"


@pytest.fixture(autouse=True)
def _fresh_limits():
    with fixture_db() as conn:
        conn.execute("DELETE FROM public.rate_limits WHERE endpoint LIKE 'agency-auth:%' OR endpoint LIKE 'auth:%'")
    yield


def _forgot(app, email: str, headers=AGENCY):
    return app.post(FORGOT, json={"email": email}, headers=headers)


def _mails(app, template="agency-reset-password"):
    return [m for m in app.app_state.auth.sender.sent if m.template == template]


def _token(mail) -> str:
    url = mail.text.splitlines()[3]
    assert url.startswith(PARTNERS + "/reset-password?token=")
    return url.split("token=", 1)[1]


def _account(email: str) -> dict:
    with fixture_db() as conn:
        row = conn.execute("SELECT a.id, a.password_hash, a.agency_id FROM public.agency_accounts a WHERE a.email = %s",
                           (email,)).fetchone()
    return {"id": row[0], "hash": row[1], "agency_id": row[2]}


def test_a_reset_link_sets_the_password_once_and_signs_every_session_out(portal):
    email = "ag-reset" + DOMAIN
    b, _, _ = owner(portal, "ag-reset")
    assert b.get("/api/v1/agency/me", headers=AGENCY).status_code == 200
    r = _forgot(portal, email.upper())
    assert (r.status_code, r.json()) == (202, GENERIC)
    [mail] = _mails(portal)
    assert mail.to == email and mail.subject == "Reset your HyperChat partner portal password"
    token = _token(mail)
    assert portal.post(RESET, json={"token": token, "new_password": NEW_PASSWORD}, headers=AGENCY).status_code == 200
    assert b.get("/api/v1/agency/me", headers=AGENCY).status_code == 401  # the old session is revoked
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.agency_sessions s JOIN public.agency_accounts a "
                            "ON a.id = s.account_id WHERE a.email = %s AND s.revoked_at IS NULL",
                            (email,)).fetchone()[0] == 0
        stored = conn.execute("SELECT token_hash FROM public.agency_password_reset_tokens t JOIN "
                              "public.agency_accounts a ON a.id = t.account_id WHERE a.email = %s",
                              (email,)).fetchone()[0]
    assert stored != token and len(stored) == 64  # only the hash is stored
    again = portal.post(RESET, json={"token": token, "new_password": "Agency-Other-Pass-79"}, headers=AGENCY)
    assert (again.status_code, again.json()["error"]) == (400, "Invalid or expired reset link. Please request a new one.")
    login_ = "/api/v1/agency/auth/login"
    assert new_browser(portal).post(login_, json={"email": email, "password": PASSWORD},
                                    headers=AGENCY).status_code == 401
    assert new_browser(portal).post(login_, json={"email": email, "password": NEW_PASSWORD},
                                    headers=AGENCY).status_code == 200


def test_unknown_inactive_and_closed_accounts_get_the_same_answer_and_no_mail(portal):
    owner(portal, "ag-inactive")
    owner(portal, "ag-shut")
    with fixture_db() as conn:
        conn.execute("UPDATE public.agency_accounts SET is_active = false WHERE email = %s", ("ag-inactive" + DOMAIN,))
        conn.execute("UPDATE public.agencies SET status = 'closed' WHERE id = (SELECT agency_id FROM "
                     "public.agency_accounts WHERE email = %s)", ("ag-shut" + DOMAIN,))
    for email in ("ag-nobody" + DOMAIN, "ag-inactive" + DOMAIN, "ag-shut" + DOMAIN):
        r = _forgot(portal, email)
        assert (r.status_code, r.json()) == (202, GENERIC)
    assert _mails(portal) == []
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.agency_password_reset_tokens").fetchone()[0] == 0


def test_a_newer_link_burns_the_older_and_an_expired_or_closed_agency_link_is_refused(portal):
    email = "ag-burn" + DOMAIN
    owner(portal, "ag-burn")
    _forgot(portal, email)
    _forgot(portal, email)
    first, second = (_token(m) for m in _mails(portal))
    body = {"new_password": NEW_PASSWORD}
    assert portal.post(RESET, json={"token": first, **body}, headers=AGENCY).status_code == 400  # burned
    with fixture_db() as conn:
        conn.execute("UPDATE public.agency_password_reset_tokens SET created_at = now() - interval '2 hours', "
                     "expires_at = now() - interval '1 minute' WHERE used_at IS NULL")
    assert portal.post(RESET, json={"token": second, **body}, headers=AGENCY).status_code == 400  # expired
    _forgot(portal, email)
    third = _token(_mails(portal)[-1])
    before = _account(email)
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'closed' WHERE id = %s", (before["agency_id"],))
    assert portal.post(RESET, json={"token": third, **body}, headers=AGENCY).status_code == 400  # closed meanwhile
    assert _account(email)["hash"] == before["hash"]


def test_the_agency_and_creator_resets_never_cross(portal):
    """The same address in both domains: each reset reaches only its own account and its links fail on the other."""
    email = "ag-both" + DOMAIN
    owner(portal, "ag-both")
    user_id = make_user(email)
    creator = new_browser(portal)
    assert login(creator, email).status_code == 200
    with fixture_db() as conn:
        user_hash = conn.execute("SELECT password_hash FROM public.users WHERE id = %s", (user_id,)).fetchone()[0]
    _forgot(portal, email)
    agency_token = _token(_mails(portal)[-1])
    assert _mails(portal, "reset-password") == []
    creator_reset = "/api/v1/auth/password/reset"
    assert portal.post(creator_reset, json={"token": agency_token, "new_password": NEW_PASSWORD}).status_code == 400
    assert portal.post(RESET, json={"token": agency_token, "new_password": NEW_PASSWORD},
                       headers=AGENCY).status_code == 200
    with fixture_db() as conn:
        assert conn.execute("SELECT password_hash FROM public.users WHERE id = %s", (user_id,)).fetchone()[0] == user_hash
        assert conn.execute("SELECT count(*) FROM public.password_reset_tokens WHERE user_id = %s",
                            (user_id,)).fetchone()[0] == 0
    assert creator.get("/api/v1/auth/session").status_code == 200  # the creator session survives the agency reset
    assert portal.post("/api/v1/auth/password/forgot", json={"email": email}).status_code == 202
    [creator_mail] = _mails(portal, "reset-password")
    creator_token = creator_mail.text.splitlines()[3].split("token=", 1)[1]
    assert portal.post(RESET, json={"token": creator_token, "new_password": "Agency-Third-Pass-79"},
                       headers=AGENCY).status_code == 400
    assert verify_password(NEW_PASSWORD, _account(email)["hash"])
    assert len(_mails(portal)) == 1  # the creator request sent no agency mail


def test_origin_rate_limits_weak_passwords_and_quiet_logs(portal):
    email = "ag-limits" + DOMAIN
    owner(portal, "ag-limits")
    capture = LogCapture()
    logging.getLogger().addHandler(capture)
    try:
        assert _forgot(portal, email, headers={}).status_code == 403
        assert _forgot(portal, email, headers={"origin": "https://hyperchat.test"}).status_code == 403
        assert [_forgot(portal, email).status_code for _ in range(4)] == [202] * 4
        assert len(_mails(portal)) == 3  # per address: 3 an hour, the 4th request sends nothing
        token = _token(_mails(portal)[-1])
        weak = portal.post(RESET, json={"token": token, "new_password": "short"}, headers=AGENCY)
        assert weak.status_code == 400 and weak.json()["error"] != "Invalid or expired reset link. Please request a new one."
        codes = [_forgot(portal, f"ag-ip{i}" + DOMAIN).status_code for i in range(7)]
        assert codes == [202] * 6 + [429]  # per IP: 10 an hour across addresses
        logs = "\n".join(capture.records)
        assert token not in logs and email not in logs and "reset-password?token" not in logs
    finally:
        logging.getLogger().removeHandler(capture)
