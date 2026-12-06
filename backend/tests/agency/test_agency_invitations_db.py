"""Partner Program G03 and the email/account half of G04 (migration 0064): creator invitations, the
atomic redemption with existing-creator protection, affiliation records and the admin path for ambiguous matches.
Real app, scratch database, synthetic rows only."""

import threading

import psycopg
import pytest

from tests.agency.test_agency_portal_db import AGENCY, owner, portal  # noqa: F401 (portal: the fixture)
from tests.integration import DOMAIN, ORIGIN, db, fixture_db, make_user, new_browser, requires_db, signed_in

pytestmark = requires_db
INV = "/api/v1/agency/invitations"
AFF = "/api/v1/admin/agency-affiliations"
AGREEMENT = ("agency-terms-v1", "c" * 64)
REFUSED = psycopg.errors.InsufficientPrivilege


def invite(b, headers, email: str) -> tuple[str, str]:
    r = b.post(INV, json={"email": email}, headers=headers)
    assert r.status_code == 201, r.text
    assert "agency_invite=" in r.json()["url"]
    return r.json()["id"], r.json()["url"].split("agency_invite=", 1)[1]


def application(local: str, mobile: str = "+91 90000 11111", youtube: str | None = None) -> str:
    """A creator application as the signup form stores it (confirmed)."""
    with db() as conn:
        return conn.execute("INSERT INTO public.user_signups (name, email, mobile_number, youtube_channel, "
                            "email_confirmed_at) VALUES ('Applicant', %s, %s, %s, now()) RETURNING id::text",
                            (local + DOMAIN, mobile, youtube)).fetchone()[0]


def redeem(token: str, signup_id: str) -> tuple:
    import hashlib
    with db() as conn:
        return conn.execute("SELECT o_result, o_affiliation_id::text FROM public.agency_invitation_redeem(%s, %s, %s, %s)",
                            (hashlib.sha256(token.encode()).hexdigest(), signup_id, *AGREEMENT)).fetchone()


def statuses(b) -> dict:
    r = b.get(INV, headers=AGENCY)
    assert r.status_code == 200, r.text
    for item in r.json()["invitations"]:  # the agency sees a status only, never why
        assert set(item) == {"id", "email", "created_at", "expires_at", "status"}
    return {i["id"]: i["status"] for i in r.json()["invitations"]}


def test_create_list_and_revoke_own_invitations_only(portal):  # noqa: F811
    b, headers, _ = owner(portal, "agi-own")
    iid, _ = invite(b, headers, "agi-creator" + DOMAIN)
    again = b.post(INV, json={"email": "AGI-CREATOR" + DOMAIN}, headers=headers)
    assert again.status_code == 409  # one open invitation per address
    assert statuses(b) == {iid: "active"}
    other, other_headers, _ = owner(portal, "agi-other")
    assert statuses(other) == {}  # agency B never sees agency A's invitations
    assert other.post(f"{INV}/{iid}/revoke", headers=other_headers).status_code == 404
    assert b.post(f"{INV}/{iid}/revoke", headers=headers).status_code == 200
    assert statuses(b) == {iid: "revoked"}
    assert b.post(f"{INV}/{iid}/revoke", headers=headers).status_code == 404
    assert b.post(INV, json={"email": "not-an-email"}, headers=headers).status_code == 422
    assert b.post(INV, json={"email": "x" + DOMAIN}, headers=AGENCY).status_code == 403  # no CSRF token


def test_only_an_active_agency_invites(portal):  # noqa: F811
    b, headers, agency_id = owner(portal, "agi-susp")
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency_id,))
    r = b.post(INV, json={"email": "agi-s" + DOMAIN}, headers=headers)
    assert (r.status_code, r.json()["error"]) == (403, "Only the owner of an active agency can do this")


def test_a_new_creator_redeems_once_and_waits_for_the_identity_check(portal):  # noqa: F811
    b, headers, agency_id = owner(portal, "agi-new")
    iid, token = invite(b, headers, "agi-fresh" + DOMAIN)
    sid = application("agi-fresh", mobile="+91 98888 77777")
    state, aff = redeem(token, sid)
    assert state == "pending_identity"
    assert redeem(token, sid)[0] == "bad_token"  # single use
    assert statuses(b) == {iid: "redeemed"}
    with db() as conn:
        assert conn.execute("SELECT agency_id::text, state, match_result, agreement_version, agreement_sha256 "
                            "FROM public.agency_affiliations WHERE id = %s", (aff,)).fetchone() == (
            agency_id, "pending_identity", "none", *AGREEMENT)
    with pytest.raises(psycopg.errors.CheckViolation), fixture_db() as conn:  # no state takes effect before G7
        conn.execute("UPDATE public.agency_affiliations SET state = 'active' WHERE id = %s", (aff,))


def test_the_invitation_is_bound_to_its_email(portal):  # noqa: F811
    b, headers, _ = owner(portal, "agi-bound")
    iid, token = invite(b, headers, "agi-intended" + DOMAIN)
    thief = application("agi-thief", mobile="+91 97777 66666")
    assert redeem(token, thief)[0] == "email_mismatch"
    assert statuses(b) == {iid: "active"}  # nothing was used up


def test_an_existing_account_is_refused_and_the_agency_learns_nothing(portal):  # noqa: F811
    b, headers, _ = owner(portal, "agi-exact")
    make_user("agi-existing" + DOMAIN)  # the address already has a HyperChat account (a creator owner, say)
    iid, token = invite(b, headers, "agi-existing" + DOMAIN)
    sid = application("agi-existing", mobile="+91 96666 55555")
    state, aff = redeem(token, sid)
    assert state == "refused"
    with db() as conn:
        assert conn.execute("SELECT match_result FROM public.agency_affiliations WHERE id = %s",
                            (aff,)).fetchone()[0] == "exact"
    assert statuses(b) == {iid: "closed"}  # the same answer as any ineligible redemption, never the reason
    assert "exact" not in b.get(INV, headers=AGENCY).text


@pytest.mark.parametrize("variant", ["fold", "mobile", "youtube"])
def test_an_ambiguous_match_goes_to_the_admin_queue(portal, variant):  # noqa: F811
    b, headers, _ = owner(portal, f"agi-amb-{variant}")
    application(f"agi.known{variant}", mobile="+91 94444 33333", youtube=f"https://youtube.com/@known{variant}")
    addr = {"fold": f"agiknown{variant}+agency{DOMAIN}"}.get(variant, f"agi-n{variant}{DOMAIN}")
    iid, token = invite(b, headers, addr)
    with db() as conn:
        sid = conn.execute("INSERT INTO public.user_signups (name, email, mobile_number, youtube_channel, "
                           "email_confirmed_at) VALUES ('Applicant', %s, %s, %s, now()) RETURNING id::text",
                           (addr, "0091 9444433333" if variant == "mobile" else "+91 91111 00000",
                            f"https://YouTube.com/@known{variant}" if variant == "youtube" else None)).fetchone()[0]
    state, aff = redeem(token, sid)
    assert state == "needs_admin_review"
    assert statuses(b) == {iid: "redeemed"}  # pending review looks like any redemption to the agency
    admin = new_browser(portal)
    admin_headers = signed_in(admin, f"agi-amb-{variant}-admin" + DOMAIN, role="admin")
    queue = admin.get(AFF).json()["affiliations"]
    assert aff in {a["id"] for a in queue}
    assert admin.post(f"{AFF}/{aff}/resolve", json={"decision": "clear"}, headers=admin_headers).status_code == 422
    if variant == "youtube":
        r = admin.post(f"{AFF}/{aff}/resolve", json={"decision": "refuse", "note": "same person"},
                       headers=admin_headers)
        assert r.status_code == 200 and r.json()["affiliation"]["state"] == "refused"
        assert statuses(b) == {iid: "closed"}
    else:
        r = admin.post(f"{AFF}/{aff}/resolve", json={"decision": "clear", "note": "different people"},
                       headers=admin_headers)
        assert r.status_code == 200 and r.json()["affiliation"]["state"] == "pending_identity"
        assert [e["action"] for e in r.json()["events"]] == ["created", "cleared"]
    again = admin.post(f"{AFF}/{aff}/resolve", json={"decision": "refuse", "note": "x"}, headers=admin_headers)
    assert again.status_code == 409


def test_concurrent_redemptions_of_one_link_create_one_affiliation(portal):  # noqa: F811
    b, headers, _ = owner(portal, "agi-race")
    _, token = invite(b, headers, "agi-racer" + DOMAIN)
    sid = application("agi-racer", mobile="+91 93333 22222")
    results, barrier = [], threading.Barrier(4)

    def go():
        barrier.wait()
        results.append(redeem(token, sid)[0])
    threads = [threading.Thread(target=go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["bad_token"] * 3 + ["pending_identity"]


def test_resolving_is_admin_only_and_enforced_step_up_guards_a_clearance(portal):  # noqa: F811
    from tests.onboarding.conftest import set_enforcement
    b, headers, _ = owner(portal, "agi-guard")
    application("agi.twin", mobile="+91 92222 11111")
    _, token = invite(b, headers, "agitwin" + DOMAIN)
    with db() as conn:
        sid = conn.execute("INSERT INTO public.user_signups (name, email, mobile_number, email_confirmed_at) "
                           "VALUES ('Twin', %s, '+91 92222 00000', now()) RETURNING id::text",
                           ("agitwin" + DOMAIN,)).fetchone()[0]
    _, aff = redeem(token, sid)
    assert b.get(AFF, headers=AGENCY).status_code == 401  # the agency session is no admin
    assert b.post(f"{AFF}/{aff}/resolve", json={"decision": "clear", "note": "x"}, headers=headers).status_code == 401
    make_user("agi-guard-root" + DOMAIN, role="admin")
    with fixture_db() as conn:
        admin_id = conn.execute("SELECT id::text FROM public.users WHERE email = %s",
                                ("agi-guard-root" + DOMAIN,)).fetchone()[0]
    set_enforcement("active")
    try:
        with pytest.raises(REFUSED), db() as conn:
            conn.execute("SELECT public.agency_affiliation_resolve(%s, %s, 'clear', 'x')", (aff, admin_id))
    finally:
        set_enforcement("draft")
    with db() as conn:
        assert conn.execute("SELECT state FROM public.agency_affiliations WHERE id = %s",
                            (aff,)).fetchone()[0] == "needs_admin_review"


def test_no_runtime_role_writes_invitations_or_affiliations_or_runs_the_match(portal):  # noqa: F811
    b, headers, agency_id = owner(portal, "agi-priv")
    iid, _ = invite(b, headers, "agi-p" + DOMAIN)
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup"):
        for sql in ("UPDATE public.agency_invitations SET revoked_at = now() WHERE id = %s",
                    "INSERT INTO public.agency_affiliation_events (affiliation_id, action) VALUES (%s, 'cleared')",
                    "SELECT public.agency_creator_match('a@b.c', NULL, NULL, NULL, %s)"):
            with pytest.raises(REFUSED), db(role) as conn:
                conn.execute(sql, (iid,))
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_readonly"):
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("SELECT token_hash FROM public.agency_invitations")


def test_the_signup_form_is_unchanged(portal):  # noqa: F811
    """CR-07 wiring waits for OD-P1, P2, P3 and P6: the public form still refuses any agency field."""
    r = portal.post("/api/v1/public/signups", json={"name": "A", "email": "agi-form" + DOMAIN,
                                                    "mobile_number": "+91 90000 00000", "agency_invite": "x"},
                    headers=ORIGIN)
    assert r.status_code == 422


# ── the agency dashboard: own aggregates only ─────────────────────────────────────────────────────────────────────

DASH = "/api/v1/agency/dashboard"


def test_the_dashboard_counts_only_this_agencys_records_by_coarse_status(portal):  # noqa: F811
    b, headers, agency_id = owner(portal, "agd-own")
    other, other_headers, _ = owner(portal, "agd-other")
    invite(other, other_headers, "agd-theirs" + DOMAIN)  # another agency's invitation never counts here
    active, _ = invite(b, headers, "agd-active" + DOMAIN)
    revoked, _ = invite(b, headers, "agd-revoked" + DOMAIN)
    b.post(f"{INV}/{revoked}/revoke", headers=headers)
    _, fresh = invite(b, headers, "agd-fresh" + DOMAIN)
    assert redeem(fresh, application("agd-fresh", mobile="+91 98123 40001"))[0] == "pending_identity"
    make_user("agd-known" + DOMAIN)
    _, known = invite(b, headers, "agd-known" + DOMAIN)
    assert redeem(known, application("agd-known", mobile="+91 98123 40002"))[0] == "refused"
    application("agd.twin", mobile="+91 98123 40003")
    _, twin = invite(b, headers, "agdtwin" + DOMAIN)
    assert redeem(twin, application("agdtwin", mobile="+91 98123 40004"))[0] == "needs_admin_review"
    r = b.get(DASH, headers=AGENCY)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "agency": {"id": agency_id, "name": "Northwind Talent", "status": "active"},
        "invitations": {"active": 1, "redeemed": 2, "closed": 1, "expired": 0, "revoked": 1, "total": 5},
        # review and identity stages are both "pending": the agency cannot tell an ambiguous match apart
        "affiliations": {"pending": 2, "active": 0, "closed": 1, "total": 3},
        "payouts": {"available": False, "reason": "country_not_enabled", "currencies": []},  # 9001: none enabled
    }
    assert "match" not in r.text and "agd-known" not in r.text and "Applicant" not in r.text
    assert other.get(DASH, headers=AGENCY).json()["invitations"]["total"] == 1
    assert active


def test_the_dashboard_needs_the_agency_session_and_origin(portal):  # noqa: F811
    b, _, _ = owner(portal, "agd-auth")
    assert b.get(DASH, headers=ORIGIN).status_code == 403  # the main site's origin
    assert new_browser(portal).get(DASH, headers=AGENCY).status_code == 401
    creator = new_browser(portal)
    signed_in(creator, "agd-creator" + DOMAIN)
    assert creator.get(DASH, headers=AGENCY).status_code == 401
