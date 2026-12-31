"""E11: the public count of approved, active agencies (owner decision A13 B), through the real app."""

from fastapi.testclient import TestClient

from tests.agency.test_agency_applications_db import AP, admin, agency_app, apply  # noqa: F401 (agency_app: fixture)
from tests.integration import fixture_db, requires_db
from tests.stepup.test_stepup_db import with_passkey

pytestmark = requires_db
URL = "/api/v1/metrics/agencies"


def _fresh() -> int:
    """The answer of a new process (an empty in-process cache)."""
    from app.main import create_app
    with TestClient(create_app(), base_url="https://testserver") as client:
        r = client.get(URL)
        assert r.status_code == 200 and r.headers["cache-control"] == "public, max-age=300"
        assert set(r.json()) == {"active_agencies"}  # one number and nothing else
        return r.json()["active_agencies"]


def _approve(app, headers, local: str, classification: str | None = "real") -> str:
    r = app.post(f"{AP}/{apply(app, local)}/approve", headers=headers)
    assert r.status_code == 200, r.text
    agency = r.json()["agency"]["id"]
    if classification:  # 0108: only an agency marked real is counted (TEST-ONLY: set as the owner)
        with fixture_db() as conn:
            conn.execute("UPDATE public.agencies SET classification = %s WHERE id = %s", (classification, agency))
    return agency


def test_only_approved_active_agencies_are_counted(agency_app):  # noqa: F811
    headers, before = admin(agency_app), _fresh()
    apply(agency_app, "count-pending")
    rejected = apply(agency_app, "count-rejected")
    r = with_passkey(agency_app, "POST", f"{AP}/{rejected}/reject", json={"reason": "no"}, headers=headers)
    assert r.status_code == 200, r.text
    assert _fresh() == before
    first, _ = (_approve(agency_app, headers, f"count-{i}") for i in range(2))
    assert _fresh() == before + 2
    for status, count in (("suspended", 1), ("active", 2), ("closed", 1)):
        with fixture_db() as conn:
            conn.execute("UPDATE public.agencies SET status = %s WHERE id = %s", (status, first))
        assert _fresh() == before + count, status


def test_a_test_agency_and_an_unclassified_one_are_not_counted(agency_app):  # noqa: F811
    headers, before = admin(agency_app), _fresh()
    _approve(agency_app, headers, "count-test", "test")
    unclassified = _approve(agency_app, headers, "count-unset", None)
    assert _fresh() == before
    with fixture_db() as conn:  # the old rule (status only) would have counted both
        old = conn.execute("SELECT count(*) FROM public.agencies g JOIN public.agency_applications a ON a.agency_id = "
                           "g.id AND a.review_status = 'approved' WHERE g.status = 'active' AND g.id = ANY(%s)",
                           ([unclassified],)).fetchone()[0]
        assert old == 1
        conn.execute("UPDATE public.agencies SET classification = 'real' WHERE id = %s", (unclassified,))
    assert _fresh() == before + 1


def test_an_agency_without_an_approved_application_is_not_counted(env):
    before = _fresh()
    with fixture_db() as conn:
        agency = conn.execute("INSERT INTO public.agencies (name, country_code) VALUES ('Unapproved', 'IN') "
                              "RETURNING id").fetchone()[0]
    try:
        assert _fresh() == before
    finally:
        with fixture_db() as conn:
            conn.execute("DELETE FROM public.agencies WHERE id = %s", (agency,))


def test_the_answer_comes_from_the_cache_until_it_expires(agency_app):  # noqa: F811
    from app.main import create_app
    headers = admin(agency_app)
    with TestClient(create_app(), base_url="https://testserver") as client:
        before = client.get(URL).json()
        _approve(agency_app, headers, "count-cached")
        assert client.get(URL).json() == before
    assert _fresh() == before["active_agencies"] + 1
