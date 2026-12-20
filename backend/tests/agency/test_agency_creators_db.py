"""Partner Program 11.12: the agency's creator roster. Read only; an agency sees only its own partnerships, never a money
figure, a reason or an existing creator's identity. Real app, scratch database, synthetic rows only."""

import hashlib

from tests.agency.test_agency_commission_rates_db import admin
from tests.agency.test_agency_invitations_db import application, invite, redeem
from tests.agency.test_agency_portal_db import AGENCY, PASSWORD, owner, portal  # noqa: F401 (portal: the fixture)
from tests.integration import DOMAIN, fixture_db, make_streamer, new_browser, requires_db

from app.agency.roster import FIELDS

pytestmark = requires_db
URL = "/api/v1/agency/creators"
AFF = "/api/v1/admin/agency-affiliations"


def mobile(local: str) -> str:
    """One number per creator: the shared helper sums character codes, so "a1" and "b0" collide and the second reads as an
    ambiguous match (needs_admin_review)."""
    return f"+91 96{int(hashlib.sha256(local.encode()).hexdigest(), 16) % 10**8:08d}"


def creator(app, b, headers, local: str, streamer: bool = False) -> tuple[str, str, str]:
    """One redeemed invitation of this agency: (invitation id, affiliation id, signup id)."""
    iid, token = invite(b, headers, local + DOMAIN)
    sid = application(local, mobile=mobile(local))
    state, aff = redeem(token, sid)
    assert state == "pending_identity"
    if streamer:
        stream = make_streamer("authtest-" + local)
        with fixture_db() as conn:
            conn.execute("UPDATE public.user_signups SET review_status = 'approved', reviewed_at = now(), "
                         "streamer_id = %s, email_confirmed_at = coalesce(email_confirmed_at, now()) WHERE id = %s",
                         (stream, sid))
    return iid, aff, sid


def roster(b) -> dict:
    r = b.get(URL, headers=AGENCY)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
    return r.json()


def test_the_roster_lists_the_agencys_creators_with_names_and_states_only(portal):  # noqa: F811
    b, headers, _ = owner(portal, "rost-own")
    iid, aff, sid = creator(portal, b, headers, "rost-own-c")
    shown = roster(b)
    assert shown["total"] == 1 and len(shown["creators"]) == 1
    row = shown["creators"][0]
    assert set(row) == FIELDS and row["invitation_id"] == iid
    assert (row["display_name"], row["onboarding"], row["partnership"]) == ("Applicant", "applied", "pending")
    assert row["joined_at"] and row["ended_at"] is None
    assert not any(w in str(shown).lower() for w in ("amount", "inr", "revenue", "donation", "kyc", "rate", "reason"))


def test_a_live_creator_shows_its_display_name_and_a_termination_its_date_but_no_cause(portal):  # noqa: F811
    b, headers, _ = owner(portal, "rost-flow")
    iid, aff, sid = creator(portal, b, headers, "rost-flow-c", streamer=True)
    row = roster(b)["creators"][0]  # approved with a live creator
    assert row["onboarding"] == "active" and row["display_name"] == "Auth Test"  # the creator's own display name
    a, h = admin(portal, "rost-flow-root")
    assert a.post(f"{AFF}/{aff}/terminate", json={"cause": "for_cause", "note": "internal"}, headers=h).status_code == 200
    ended = roster(b)["creators"][0]
    assert ended["partnership"] == "terminated" and ended["ended_at"]
    assert "for_cause" not in str(ended) and "internal" not in str(ended)


def test_a_review_stage_and_a_refusal_never_name_a_person(portal):  # noqa: F811
    b, headers, _ = owner(portal, "rost-hide")
    ambiguous = creator(portal, b, headers, "rost-hide-a")
    refused = creator(portal, b, headers, "rost-hide-r")
    with fixture_db() as conn:
        conn.execute("UPDATE public.agency_affiliations SET state = 'needs_admin_review', match_result = 'ambiguous' "
                     "WHERE id = %s", (ambiguous[1],))
        conn.execute("UPDATE public.agency_affiliations SET state = 'refused', match_result = 'exact' WHERE id = %s",
                     (refused[1],))
    rows = {r["invitation_id"]: r for r in roster(b)["creators"]}
    assert (rows[ambiguous[0]]["display_name"], rows[ambiguous[0]]["onboarding"], rows[ambiguous[0]]["partnership"]) == (
        None, None, "pending")
    assert (rows[refused[0]]["display_name"], rows[refused[0]]["onboarding"], rows[refused[0]]["partnership"]) == (
        None, None, "closed")
    assert "ambiguous" not in str(rows) and "exact" not in str(rows) and "Applicant" not in str(rows)


def test_each_agency_sees_only_its_own_creators_and_the_list_pages(portal):  # noqa: F811
    b1, h1, _ = owner(portal, "rost-iso-a")
    b2, h2, _ = owner(portal, "rost-iso-b")
    mine = [creator(portal, b1, h1, f"rost-iso-a{i}")[0] for i in range(3)]
    theirs = creator(portal, b2, h2, "rost-iso-b0")[0]
    first = roster(b1)
    assert first["total"] == 3 and {r["invitation_id"] for r in first["creators"]} == set(mine)
    assert [r["invitation_id"] for r in roster(b2)["creators"]] == [theirs]
    page = b1.get(URL, params={"limit": 2, "offset": 2}, headers=AGENCY).json()
    assert page["total"] == 3 and len(page["creators"]) == 1
    assert b1.get(URL, params={"limit": 0}, headers=AGENCY).status_code == 422
    assert new_browser(portal).get(URL, headers=AGENCY).status_code == 401
    assert new_browser(portal).get(URL).status_code in (401, 403)


def test_a_restricted_agency_is_refused(portal):  # noqa: F811
    b, headers, agency_id = owner(portal, "rost-restricted")
    creator(portal, b, headers, "rost-restricted-c")
    a, h = admin(portal, "rost-restricted-root")
    assert a.post(f"/api/v1/admin/agencies/{agency_id}/close", json={"cause": "agency_request", "note": "ended"},
                  headers=h).status_code == 200
    restricted = new_browser(portal)
    assert restricted.post("/api/v1/agency/auth/login", json={"email": "rost-restricted" + DOMAIN, "password": PASSWORD},
                           headers=AGENCY).status_code == 200
    r = restricted.get(URL, headers=AGENCY)
    assert r.status_code == 403 and r.json()["error"].startswith("This closed agency")
