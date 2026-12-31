"""The Partner Program terms without a database: what the public read names, and the answer to a form with other terms."""

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.routers.agency import _guard

URL = "/api/v1/public/legal/agency-terms"
VERSION, SHA = "2026-12-test", "a" * 64


@pytest.mark.parametrize("version,sha256,shown", [
    (VERSION, SHA, {"version": VERSION, "sha256": SHA}),
    ("", SHA, None), (VERSION, "", None), ("", "", None)])
def test_the_read_names_exactly_the_terms_the_form_accepts_or_none(version, sha256, shown):
    application = create_app()
    settings = application.state.settings.model_copy(update={"agency_terms_version": version,
                                                                 "agency_terms_sha256": sha256})
    application.state.settings = settings
    r = TestClient(application).get(URL)
    assert (r.status_code, r.json()) == (200, {"agency_terms": shown}), r.text
    assert r.headers["cache-control"] == "no-store"
    assert "set-cookie" not in r.headers


@pytest.mark.parametrize("change", [{"terms_version": "old"}, {"terms_sha256": "b" * 64}, {"accept_terms": False}])
def test_a_form_without_the_current_terms_is_refused_with_a_code(change):
    """The code tells the page to read the terms again. No service is there: nothing may be stored."""
    application = create_app()
    application.state.settings = application.state.settings.model_copy(update={"agency_terms_version": VERSION,
                                                                              "agency_terms_sha256": SHA})
    application.dependency_overrides[_guard] = lambda: None
    form = {"organization_name": "Terms Test", "organization_type": "agency", "country_code": "IN",
            "representative_name": "Test Contact", "contact_email": "terms@example.com", "description": "A test.",
            "terms_version": VERSION, "terms_sha256": SHA, "accept_terms": True, **change}
    r = TestClient(application).post("/api/v1/public/agency-applications", json=form)
    assert (r.status_code, r.json()) == (400, {"error": "Accept the current Partner Program terms to apply",
                                               "code": "terms_not_accepted"}), r.text
    assert r.headers["cache-control"] == "no-store"
