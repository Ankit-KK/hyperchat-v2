"""Partner Program 11.13: the agency's agreements view. Read only; the approved rate per creator, its dates and what the
creator accepted; never a margin, a cost or a reason. Real app, scratch database, synthetic rows only."""

from datetime import UTC, datetime, timedelta

from tests.agency.test_agency_commission_rates_db import admin, admin_id
from tests.agency.test_agency_creators_db import creator
from tests.agency.test_agency_invitations_db import AGREEMENT
from tests.agency.test_agency_portal_db import AGENCY, PASSWORD, owner, portal  # noqa: F401 (portal: the fixture)
from tests.integration import DOMAIN, fixture_db, new_browser, requires_db

pytestmark = requires_db
URL = "/api/v1/agency/agreements"
AFF = "/api/v1/admin/agency-affiliations"


def seed_rate(aff: str, rate_bp: int, start: datetime, actor: str) -> None:
    """TEST-ONLY: a rate row written directly by the owner (the admin route refuses every rate until costs exist)."""
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.agency_commission_rates (affiliation_id, agency_id, rate_bp, effective_from, "
                     "set_by, reason, created_at) SELECT a.id, a.agency_id, %s, %s, %s, 'private admin reason', %s "
                     "FROM public.agency_affiliations a WHERE a.id = %s",
                     (rate_bp, start, actor, start - timedelta(days=2), aff))


def agreements(b) -> dict:
    r = b.get(URL, headers=AGENCY)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
    return r.json()


def test_the_agreement_shows_what_the_creator_accepted_and_the_rate_schedule_only(portal):  # noqa: F811
    b, headers, _ = owner(portal, "agr-own")
    iid, aff, _ = creator(portal, b, headers, "agr-own-c")
    a, h = admin(portal, "agr-own-root")
    actor = admin_id("agr-own-root")
    now = datetime.now(UTC)
    seed_rate(aff, 250, now - timedelta(days=1), actor)
    seed_rate(aff, 300, now + timedelta(days=3), actor)
    shown = agreements(b)
    assert shown["total"] == 1
    row = shown["agreements"][0]
    assert set(row) == {"invitation_id", "display_name", "partnership", "agreement", "rate", "ended_at"}
    assert row["invitation_id"] == iid and row["partnership"] == "pending" and row["display_name"] == "Applicant"
    assert (row["agreement"]["version"], row["agreement"]["sha256"]) == tuple(AGREEMENT)
    assert row["agreement"]["accepted_at"]
    assert row["rate"]["current_bp"] == 250  # the later one has not started
    assert [s["rate_bp"] for s in row["rate"]["schedule"]] == [250, 300]
    assert all(set(s) == {"rate_bp", "effective_from"} for s in row["rate"]["schedule"])
    text = str(shown).lower()
    assert not any(w in text for w in ("margin", "cost", "ceiling", "reason", "set_by", "previous", "loss", "amount"))


def test_no_rate_means_none_and_a_termination_ends_the_current_rate_but_keeps_the_history(portal):  # noqa: F811
    b, headers, _ = owner(portal, "agr-end")
    iid, aff, _ = creator(portal, b, headers, "agr-end-c")
    row = agreements(b)["agreements"][0]
    assert row["rate"] == {"current_bp": None, "schedule": []}
    a, h = admin(portal, "agr-end-root")
    seed_rate(aff, 200, datetime.now(UTC) - timedelta(days=1), admin_id("agr-end-root"))
    assert agreements(b)["agreements"][0]["rate"]["current_bp"] == 200
    assert a.post(f"{AFF}/{aff}/terminate", json={"cause": "admin_decision"}, headers=h).status_code == 200
    ended = agreements(b)["agreements"][0]
    assert ended["partnership"] == "terminated" and ended["ended_at"]
    assert ended["rate"]["current_bp"] is None and [s["rate_bp"] for s in ended["rate"]["schedule"]] == [200]


def test_only_own_agreements_and_never_one_in_review_or_refused(portal):  # noqa: F811
    b1, h1, _ = owner(portal, "agr-iso-a")
    b2, h2, _ = owner(portal, "agr-iso-b")
    mine = creator(portal, b1, h1, "agr-iso-a1")
    review = creator(portal, b1, h1, "agr-iso-a2")
    refused = creator(portal, b1, h1, "agr-iso-a3")
    theirs = creator(portal, b2, h2, "agr-iso-b1")
    with fixture_db() as conn:
        conn.execute("UPDATE public.agency_affiliations SET state = 'needs_admin_review', match_result = 'ambiguous' "
                     "WHERE id = %s", (review[1],))
        conn.execute("UPDATE public.agency_affiliations SET state = 'refused', match_result = 'exact' WHERE id = %s",
                     (refused[1],))
    first = agreements(b1)
    assert first["total"] == 1 and [r["invitation_id"] for r in first["agreements"]] == [mine[0]]
    assert [r["invitation_id"] for r in agreements(b2)["agreements"]] == [theirs[0]]
    assert b1.get(URL, params={"limit": 0}, headers=AGENCY).status_code == 422
    assert new_browser(portal).get(URL, headers=AGENCY).status_code == 401


def test_a_restricted_agency_is_refused(portal):  # noqa: F811
    b, headers, agency_id = owner(portal, "agr-restricted")
    creator(portal, b, headers, "agr-restricted-c")
    a, h = admin(portal, "agr-restricted-root")
    assert a.post(f"/api/v1/admin/agencies/{agency_id}/close", json={"cause": "agency_request", "note": "ended"},
                  headers=h).status_code == 200
    restricted = new_browser(portal)
    assert restricted.post("/api/v1/agency/auth/login", json={"email": "agr-restricted" + DOMAIN, "password": PASSWORD},
                           headers=AGENCY).status_code == 200
    assert restricted.get(URL, headers=AGENCY).status_code == 403
