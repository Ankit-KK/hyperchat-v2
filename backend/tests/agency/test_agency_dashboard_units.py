"""The agency dashboard's affiliation view (no database): every status the response names is reachable."""

from app.routers.agency_portal import AFFILIATION_VIEW


def test_the_affiliation_view_covers_every_status_the_dashboard_exposes():
    # "closed" is also the default for any state the view does not name (leak-safe)
    assert set(AFFILIATION_VIEW.values()) | {"closed"} == {"pending", "active", "closed"}
    assert AFFILIATION_VIEW["active"] == "active"
    assert AFFILIATION_VIEW["needs_admin_review"] == AFFILIATION_VIEW["pending_identity"] == "pending"
