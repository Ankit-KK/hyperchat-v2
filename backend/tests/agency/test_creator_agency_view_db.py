"""The creator's view of its own agency partnership (Partner Program PDP 4.2; GET .../streamers/{streamer}/agency)."""

import pytest

from tests.agency.test_agency_commission_rates_db import AFF, admin, affiliation
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.integration import DOMAIN, db, fixture_db, make_streamer, new_browser, requires_db, signed_in, \
    update_streamer

pytestmark = requires_db
FIELDS = {"agency_name", "status", "accepted_at", "terminated_at"}


def url(local: str) -> str:
    return f"/api/v1/dashboard/streamers/authtest-{local}/agency"


def creator(app, local: str, streamer: str):
    """The creator's owner, signed in."""
    b = new_browser(app)
    signed_in(b, local + "-owner" + DOMAIN)
    with db() as conn:
        uid = conn.execute("SELECT id::text FROM public.users WHERE email = %s", (local + "-owner" + DOMAIN,)).fetchone()[0]
    update_streamer(streamer, user_id=uid)
    return b


def view(b, local: str) -> dict:
    r = b.get(url(local))
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
    assert set(r.json()) == {"partnership"} and set(r.json()["partnership"]) == FIELDS
    return r.json()["partnership"]


def test_the_creator_sees_its_agency_status_and_dates_only(portal):  # noqa: F811
    aff, sid = affiliation(portal, "agv-own")
    with db() as conn:
        name, accepted = conn.execute("SELECT g.name, f.accepted_at FROM public.agency_affiliations f "
                                      "JOIN public.agencies g ON g.id = f.agency_id WHERE f.id = %s", (aff,)).fetchone()
    b = creator(portal, "agv-own", sid)
    shown = view(b, "agv-own")
    assert (shown["agency_name"], shown["status"], shown["terminated_at"]) == (name, "pending", None)
    assert shown["accepted_at"][:19] == accepted.isoformat()[:19]
    ab, headers = admin(portal, "agv-boss")
    r = ab.post(f"{AFF}/{aff}/terminate", json={"cause": "for_cause", "note": "agv internal note"}, headers=headers)
    assert r.status_code == 200, r.text
    ended = view(b, "agv-own")
    assert ended["status"] == "terminated" and ended["terminated_at"] and ended["accepted_at"] == shown["accepted_at"]
    assert "for_cause" not in str(ended) and "internal note" not in str(ended)


@pytest.mark.parametrize("state,match,shown", [("needs_admin_review", "ambiguous", "pending"),
                                               ("refused", "exact", "closed")])
def test_a_review_stage_and_a_refusal_are_shown_without_their_reason(portal, state, match, shown):  # noqa: F811
    local = "agv-" + state[:3]
    aff, sid = affiliation(portal, local)
    with fixture_db() as conn:  # a state the review leaves
        conn.execute("UPDATE public.agency_affiliations SET state = %s, match_result = %s WHERE id = %s", (state, match, aff))
    body = creator(portal, local, sid).get(url(local))
    assert body.json()["partnership"]["status"] == shown
    assert state not in body.text.replace("closed", "") and match not in body.text


def test_no_agency_is_null_and_no_one_else_can_read_it(portal):  # noqa: F811
    _, sid = affiliation(portal, "agv-mine")
    creator(portal, "agv-mine", sid)
    other = creator(portal, "agv-other", make_streamer("authtest-agv-other"))
    assert other.get(url("agv-other")).json() == {"partnership": None}
    assert other.get(url("agv-mine")).status_code == 403
    assert new_browser(portal).get(url("agv-mine")).status_code == 401
