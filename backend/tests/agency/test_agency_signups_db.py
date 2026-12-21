"""Agency invitations wired into the creator application form (migration 0078, CR-07; owner OD-P1, OD-P2, OD-P6).
Real app, scratch database, synthetic rows only: the link goes in with the form, the confirmation email names the
agency, confirming redeems it; an existing account or application is rejected and told privately, and every answer
the applicant or the agency gets is the same."""

import hashlib

import psycopg
import pytest

from tests.agency.test_agency_invitations_db import application, invite, statuses
from tests.agency.test_agency_portal_db import AGENCY, owner, portal  # noqa: F401 (portal: the fixture)
from tests.integration import DOMAIN, ORIGIN, db, fixture_db, make_user, requires_db

pytestmark = requires_db
S = "/api/v1/public/signups"
AGREEMENT = ("creator-agreement-v1", "d" * 64)
REFUSED = psycopg.errors.InsufficientPrivilege
REASON_PREFIX = "Not eligible through an agency invitation"


@pytest.fixture
def app(portal):  # noqa: F811
    portal.app_state.settings.agency_creator_agreement_version, \
        portal.app_state.settings.agency_creator_agreement_sha256 = AGREEMENT
    return portal


def form(local: str, token: str, mobile: str = "+91 91111 22222", **extra) -> dict:
    return {"name": "Invited Creator", "email": local + DOMAIN, "mobile_number": mobile, "agency_invite": token,
            "agreement_version": AGREEMENT[0], "agreement_sha256": AGREEMENT[1], "accept_agreement": True, **extra}


def submit(app, body: dict):
    r = app.post(S, json=body, headers=ORIGIN)
    assert (r.status_code, r.json()) == (201, {"status": "received"}), r.text
    return app.app_state.auth.sender.sent[-1] if app.app_state.auth.sender.sent else None


def confirm(app) -> None:
    r = app.post(S + "/confirm", json={"token": app.app_state.auth.sender.last_token()}, headers=ORIGIN)
    assert (r.status_code, r.json()) == (200, {"status": "confirmed"}), r.text  # the same for every outcome


def signup(email: str) -> tuple:
    with db() as conn:
        return conn.execute("SELECT id::text, review_status, rejection_reason, reviewed_by FROM public.user_signups "
                            "WHERE email = %s", (email,)).fetchone()


def affiliation(signup_id: str) -> tuple | None:
    with db() as conn:
        return conn.execute("SELECT state, match_result, agreement_version, agreement_sha256 "
                            "FROM public.agency_affiliations WHERE signup_id = %s", (signup_id,)).fetchone()


def test_a_new_creator_applies_through_the_link_and_redeems_it_on_confirmation(app):
    b, headers, _ = owner(app, "ags-new")
    iid, token = invite(b, headers, "ags-fresh" + DOMAIN)
    mail = submit(app, form("ags-fresh", token))
    assert (mail.template, mail.to) == ("confirm-application-agency", "ags-fresh" + DOMAIN)
    assert "Northwind Talent" in mail.html and "Northwind Talent" in mail.text  # the inviting agency is named
    sid = signup("ags-fresh" + DOMAIN)[0]
    assert statuses(b) == {iid: "active"}  # nothing is redeemed before the mailbox click
    assert affiliation(sid) is None
    confirm(app)
    assert affiliation(sid) == ("pending_identity", "none", *AGREEMENT)
    assert statuses(b) == {iid: "redeemed"}
    assert signup("ags-fresh" + DOMAIN)[1] == "submitted"  # a plain application for HyperChat review


def test_the_prefill_names_the_agency_and_the_agreement_and_never_the_address(app):
    b, headers, _ = owner(app, "ags-pre")
    iid, token = invite(b, headers, "ags-pre-c" + DOMAIN)
    r = app.post(S + "/agency-invitation", json={"agency_invite": token}, headers=ORIGIN)
    assert r.status_code == 200 and set(r.json()) == {"agency_name", "agreement_version", "agreement_sha256"}
    assert (r.json()["agreement_version"], r.json()["agreement_sha256"]) == AGREEMENT
    assert "ags-pre-c" not in r.text and r.headers["cache-control"] == "no-store"
    assert app.post(S + "/agency-invitation", json={"agency_invite": "f" * 64}, headers=ORIGIN).status_code == 404
    assert b.post(f"/api/v1/agency/invitations/{iid}/revoke", headers=headers).status_code == 200
    assert app.post(S + "/agency-invitation", json={"agency_invite": token}, headers=ORIGIN).status_code == 404
    assert app.post(S + "/agency-invitation", json={"agency_invite": token},
                    headers={"origin": "https://evil.invalid"}).status_code == 403


def test_the_agreement_must_be_the_configured_one_and_accepted(app):
    b, headers, _ = owner(app, "ags-agr")
    _, token = invite(b, headers, "ags-agr-c" + DOMAIN)
    for change in ({"agreement_version": "old-v0"}, {"agreement_sha256": "e" * 64}, {"accept_agreement": False}):
        r = app.post(S, json=form("ags-agr-c", token, **change), headers=ORIGIN)
        assert r.status_code == 400 and r.json()["error"].startswith("Accept the current creator agreement")
    partial = form("ags-agr-c", token)
    del partial["agreement_sha256"]
    assert app.post(S, json=partial, headers=ORIGIN).status_code == 422
    assert app.post(S, json=form("ags-agr-c", "not-a-token"), headers=ORIGIN).status_code == 422
    app.app_state.settings.agency_creator_agreement_version = ""
    with db() as conn:  # five form posts so far: the per-IP limit (5 an hour) would answer next
        conn.execute("DELETE FROM public.rate_limits WHERE endpoint LIKE 'signup:%'")
    assert app.post(S, json=form("ags-agr-c", token), headers=ORIGIN).status_code == 503
    assert app.post(S + "/agency-invitation", json={"agency_invite": token}, headers=ORIGIN).status_code == 503
    assert signup("ags-agr-c" + DOMAIN) is None  # nothing was stored


def test_an_existing_account_is_rejected_told_privately_and_the_agency_sees_closed(app):
    b, headers, _ = owner(app, "ags-exact")
    make_user("ags-known" + DOMAIN)  # the address already has a HyperChat account
    with fixture_db() as conn:
        user_before = conn.execute("SELECT * FROM public.users WHERE email = %s", ("ags-known" + DOMAIN,)).fetchone()
    iid, token = invite(b, headers, "ags-known" + DOMAIN)
    submit(app, form("ags-known", token))
    sent = len(app.app_state.auth.sender.sent)
    confirm(app)
    sid, status, reason, reviewer = signup("ags-known" + DOMAIN)
    assert (status, reviewer) == ("rejected", None) and reason.startswith(REASON_PREFIX)  # OD-P2, by nobody
    assert affiliation(sid)[:2] == ("refused", "exact")
    with fixture_db() as conn:
        assert conn.execute("SELECT action, actor_user_id FROM public.application_events WHERE signup_id = %s",
                            (sid,)).fetchall() == [("reject", None)]
        assert conn.execute("SELECT * FROM public.users WHERE email = %s",
                            ("ags-known" + DOMAIN,)).fetchone() == user_before  # the account is untouched
    notice = app.app_state.auth.sender.sent[sent:]
    assert [(m.template, m.to) for m in notice] == [("agency-invitation-not-eligible", "ags-known" + DOMAIN)]
    assert "Northwind" not in notice[0].html  # the address owner is not told which agency either
    assert statuses(b) == {iid: "closed"}
    assert "exact" not in b.get("/api/v1/agency/invitations", headers=AGENCY).text


def test_an_address_with_a_confirmed_application_is_told_and_nothing_else_changes(app):
    b, headers, _ = owner(app, "ags-dup")
    with fixture_db() as conn:  # confirmed (as the runtime role, 0051's trigger would store it unconfirmed)
        earlier = conn.execute("INSERT INTO public.user_signups (name, email, mobile_number, email_confirmed_at) "
                               "VALUES ('Earlier', %s, '+91 90000 22222', now()) RETURNING id::text",
                               ("ags-dup-c" + DOMAIN,)).fetchone()[0]
    iid, token = invite(b, headers, "ags-dup-c" + DOMAIN)
    app.app_state.auth.sender.sent.clear()
    submit(app, form("ags-dup-c", token))
    assert [(m.template, m.to) for m in app.app_state.auth.sender.sent] == [
        ("agency-invitation-not-eligible", "ags-dup-c" + DOMAIN)]
    assert signup("ags-dup-c" + DOMAIN) == (earlier, "submitted", None, None)  # the earlier application is untouched
    assert statuses(b) == {iid: "active"}  # not burned by a request the agency itself could have made
    app.app_state.auth.sender.sent.clear()
    other_token = hashlib.sha256(b"never issued").hexdigest()  # a link never issued to the address: no email at all
    submit(app, form("ags-dup-c", other_token))
    assert app.app_state.auth.sender.sent == []


def test_a_link_for_another_address_leaves_a_plain_application(app):
    b, headers, _ = owner(app, "ags-mis")
    iid, token = invite(b, headers, "ags-intended" + DOMAIN)
    mail = submit(app, form("ags-other", token, mobile="+91 91111 33333"))
    assert mail.template == "confirm-application"  # no agency is named for a link that is not this address's
    confirm(app)
    sid, status, _, _ = signup("ags-other" + DOMAIN)
    assert status == "submitted" and affiliation(sid) is None
    assert statuses(b) == {iid: "active"}


def test_the_first_agency_link_wins_for_an_unconfirmed_application(app):
    first, first_headers, _ = owner(app, "ags-first")
    second, second_headers, second_id = owner(app, "ags-second")
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET name = 'Second Agency Co' WHERE id = %s", (second_id,))
    iid1, token1 = invite(first, first_headers, "ags-both" + DOMAIN)
    iid2, token2 = invite(second, second_headers, "ags-both" + DOMAIN)
    submit(app, form("ags-both", token1))
    mail = submit(app, form("ags-both", token2))
    assert "Northwind Talent" in mail.html and "Second Agency" not in mail.html
    confirm(app)
    assert statuses(first) == {iid1: "redeemed"} and statuses(second) == {iid2: "active"}


def test_an_admin_refusing_an_ambiguous_match_rejects_that_application_only(app):
    b, headers, _ = owner(app, "ags-amb")
    earlier = application("ags.twin", mobile="+91 95555 44444")
    _, token = invite(b, headers, "agstwin" + DOMAIN)  # the folded form of an earlier application's address
    submit(app, form("agstwin", token, mobile="+91 95555 00000"))
    confirm(app)
    sid = signup("agstwin" + DOMAIN)[0]
    assert affiliation(sid)[:2] == ("needs_admin_review", "ambiguous")
    assert signup("agstwin" + DOMAIN)[1] == "submitted"
    make_user("ags-amb-root" + DOMAIN, role="admin")
    with fixture_db() as conn:
        admin_id = conn.execute("SELECT id::text FROM public.users WHERE email = %s",
                                ("ags-amb-root" + DOMAIN,)).fetchone()[0]
    with db() as conn:  # a refusal needs no step-up
        assert conn.execute("SELECT public.agency_affiliation_resolve(%s, %s, 'refuse', 'same person')",
                            (affiliation_id(sid), admin_id)).fetchone()[0] == "refused"
    assert signup("agstwin" + DOMAIN)[1] == "rejected"
    with db() as conn:
        assert conn.execute("SELECT review_status FROM public.user_signups WHERE id = %s",
                            (earlier,)).fetchone()[0] == "submitted"


def affiliation_id(signup_id: str) -> str:
    with db() as conn:
        return conn.execute("SELECT id::text FROM public.agency_affiliations WHERE signup_id = %s",
                            (signup_id,)).fetchone()[0]


def test_only_a_confirmed_application_redeems_and_the_runtime_roles_reach_nothing_else(app):
    b, headers, _ = owner(app, "ags-priv")
    iid, token = invite(b, headers, "ags-priv-c" + DOMAIN)
    submit(app, form("ags-priv-c", token))
    sid = signup("ags-priv-c" + DOMAIN)[0]
    with db() as conn:
        assert conn.execute("SELECT public.agency_signup_redeem(%s, %s)", (sid, "0" * 64)).fetchone()[0] ==             "not_confirmed"
    assert statuses(b) == {iid: "active"}
    th = hashlib.sha256(token.encode()).hexdigest()
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_readonly"):
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("SELECT * FROM public.agency_signup_context")
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("SELECT public.agency_invitation_redeem(%s, %s, %s, %s)", (th, sid, *AGREEMENT))
    for role in ("hyperchat_worker", "hyperchat_readonly", "hyperchat_auth"):
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("SELECT public.agency_signup_redeem(%s, %s)", (sid, "0" * 64))


# ── consent: only a link whose email named the agency accepts it (coordinator review of #287) ──────────────────

def fresh_limits() -> None:
    with db() as conn:  # this file's form posts share one client IP (5 an hour)
        conn.execute("DELETE FROM public.rate_limits WHERE endpoint LIKE 'signup:%'")


def plain(local: str, mobile: str) -> dict:
    return {"name": "Plain Creator", "email": local + DOMAIN, "mobile_number": mobile}


def click(app, token: str) -> None:
    r = app.post(S + "/confirm", json={"token": token}, headers=ORIGIN)
    assert (r.status_code, r.json()) == (200, {"status": "confirmed"}), r.text


def named(signup_id: str) -> list:
    with fixture_db() as conn:
        return [r[0] for r in conn.execute("SELECT agency_invite_hash FROM public.signup_confirm_tokens "
                                           "WHERE signup_id = %s ORDER BY created_at", (signup_id,))]


def test_an_old_plain_link_never_accepts_an_agency_once_the_email_limit_held_the_named_one_back(app):
    fresh_limits()
    b, headers, _ = owner(app, "ags-lim")
    iid, token = invite(b, headers, "ags-lim-c" + DOMAIN)
    sent = len(app.app_state.auth.sender.sent)
    submit(app, plain("ags-lim-c", "+91 91111 55555"))  # email 1 of 3 this hour
    for _ in range(2):  # emails 2 and 3: the address's limit is used up
        assert app.post(S + "/resend", json={"email": "ags-lim-c" + DOMAIN}, headers=ORIGIN).status_code == 202
    assert len(app.app_state.auth.sender.sent) == sent + 3
    old_plain = app.app_state.auth.sender.last_token()
    app.post(S, json=form("ags-lim-c", token, mobile="+91 91111 55555"), headers=ORIGIN)
    assert len(app.app_state.auth.sender.sent) == sent + 3  # the limit held the agency email back
    sid = signup("ags-lim-c" + DOMAIN)[0]
    click(app, old_plain)
    assert signup("ags-lim-c" + DOMAIN)[1] == "submitted" and affiliation(sid) is None  # confirmed, plain
    assert statuses(b) == {iid: "active"}  # the invitation stays open


def test_a_link_sent_before_the_invitation_was_recorded_never_accepts_it(app):
    fresh_limits()
    b, headers, _ = owner(app, "ags-win")
    iid, token = invite(b, headers, "ags-win-c" + DOMAIN)
    submit(app, plain("ags-win-c", "+91 91111 66666"))
    before = app.app_state.auth.sender.last_token()
    sid = signup("ags-win-c" + DOMAIN)[0]
    with db() as conn:  # the window: the invitation recorded, the old plain link not yet replaced
        assert conn.execute("SELECT public.agency_signup_context_set(%s, %s, %s, %s)",
                            (sid, hashlib.sha256(token.encode()).hexdigest(), *AGREEMENT)).fetchone()[0] == "set"
    assert named(sid) == [None]
    click(app, before)
    assert affiliation(sid) is None and statuses(b) == {iid: "active"}


def test_the_named_link_redeems_and_records_what_it_named(app):
    fresh_limits()
    b, headers, _ = owner(app, "ags-nam")
    iid, token = invite(b, headers, "ags-nam-c" + DOMAIN)
    mail = submit(app, form("ags-nam-c", token, mobile="+91 91111 77777"))
    assert mail.template == "confirm-application-agency"
    sid = signup("ags-nam-c" + DOMAIN)[0]
    assert named(sid) == [hashlib.sha256(token.encode()).hexdigest()]
    confirm(app)
    assert affiliation(sid)[0] == "pending_identity" and statuses(b) == {iid: "redeemed"}


def test_a_link_that_named_one_invitation_never_redeems_another_and_no_writer_can_rename_it(app):
    fresh_limits()
    first, first_headers, _ = owner(app, "ags-ab1")
    second, second_headers, _ = owner(app, "ags-ab2")
    iid_a, token_a = invite(first, first_headers, "ags-ab-c" + DOMAIN)
    iid_b, token_b = invite(second, second_headers, "ags-ab-c" + DOMAIN)
    submit(app, form("ags-ab-c", token_a, mobile="+91 91111 88888"))
    link = app.app_state.auth.sender.last_token()
    sid = signup("ags-ab-c" + DOMAIN)[0]
    hash_b = hashlib.sha256(token_b.encode()).hexdigest()
    with db() as conn:  # the API's role can neither rename a link nor plant a name on a new one
        with pytest.raises(REFUSED):
            conn.execute("UPDATE public.signup_confirm_tokens SET agency_invite_hash = %s WHERE signup_id = %s",
                         (hash_b, sid))
    with db() as conn:
        conn.execute("INSERT INTO public.signup_confirm_tokens (signup_id, token_hash, expires_at, agency_invite_hash) "
                     "VALUES (%s, %s, now() + interval '1 hour', %s)", (sid, "f" * 64, hash_b))
    assert named(sid)[-1] == hashlib.sha256(token_a.encode()).hexdigest()  # what A's context names, never B
    with fixture_db() as conn:  # TEST-ONLY: the recorded invitation becomes B behind the link that named A
        conn.execute("DELETE FROM public.signup_confirm_tokens WHERE token_hash = %s", ("f" * 64,))
        conn.execute("UPDATE public.agency_signup_context SET invitation_token_hash = %s WHERE signup_id = %s",
                     (hash_b, sid))
    click(app, link)
    assert affiliation(sid) is None
    assert statuses(first) == {iid_a: "active"} and statuses(second) == {iid_b: "active"}
