"""GET /api/v1/public/legal/agency-terms without a database: which Partner Program terms an application must accept."""

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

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
