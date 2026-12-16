"""E11: the public count of approved, active agencies marked real (owner decision A13 B, migration 0108), through the
real app."""

from fastapi.testclient import TestClient

from tests.agency.test_agency_applications_db import AP, admin, agency_app, apply  # noqa: F401 (agency_app: fixture)
from tests.integration import fixture_db, requires_db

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


def _approve(app, headers, local: str) -> str:
    r = app.post(f"{AP}/{apply(app, local)}/approve", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["agency"]["id"]


def _mark(agency: str, classification: str | None) -> None:
    """The stored value alone; the administrator's route to it is tested in test_agency_classification_db.py."""
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET classification = %s WHERE id = %s", (classification, agency))


def test_only_agencies_marked_real_are_counted(agency_app):  # noqa: F811
    headers, before = admin(agency_app), _fresh()
    agency = _approve(agency_app, headers, "count-marked")
    assert _fresh() == before  # approved and active, but nobody marked it
    for classification, count in (("test", 0), ("real", 1), ("test", 0), ("real", 1), (None, 0)):
        _mark(agency, classification)
        assert _fresh() == before + count, classification


def test_only_approved_active_agencies_are_counted(agency_app):  # noqa: F811
    headers, before = admin(agency_app), _fresh()
    apply(agency_app, "count-pending")
    rejected = apply(agency_app, "count-rejected")
    assert agency_app.post(f"{AP}/{rejected}/reject", json={"reason": "no"}, headers=headers).status_code == 200
    assert _fresh() == before
    first, second = (_approve(agency_app, headers, f"count-{i}") for i in range(2))
    for agency in (first, second):
        _mark(agency, "real")
    assert _fresh() == before + 2
    for status, count in (("suspended", 1), ("active", 2), ("closed", 1)):
        with fixture_db() as conn:
            conn.execute("UPDATE public.agencies SET status = %s WHERE id = %s", (status, first))
        assert _fresh() == before + count, status


def test_an_agency_without_an_approved_application_is_not_counted(env):
    before = _fresh()
    with fixture_db() as conn:
        agency = conn.execute("INSERT INTO public.agencies (name, country_code, classification) VALUES "
                              "('Unapproved', 'IN', 'real') "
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
        _mark(_approve(agency_app, headers, "count-cached"), "real")
        assert client.get(URL).json() == before
    assert _fresh() == before["active_agencies"] + 1
