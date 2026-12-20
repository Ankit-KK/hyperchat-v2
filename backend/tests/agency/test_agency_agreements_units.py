"""Partner Program 11.13: the agreements query reads no admin-only or money column."""

from app.agency.agreements import AGREEMENTS_SQL, agreement_view


def test_the_query_reads_no_admin_only_or_money_column():
    sql = AGREEMENTS_SQL.lower()
    for word in ("set_by", "reason", "previous_rate", "margin", "cost", "ceiling", "loss", "donation", "amount",
                 "ledger", "accrual", "invoice", "kyc", "match_result"):
        assert word not in sql, word
    assert "f.state not in ('needs_admin_review', 'refused')" in sql  # nothing in review or refused


def test_the_view_has_the_documented_shape():
    row = {"invitation_id": "i", "display_name": None, "partnership": "pending", "agreement_version": "v1",
           "agreement_sha256": "a" * 64, "accepted_at": None, "ended_at": None, "current_rate_bp": 250,
           "schedule": [{"rate_bp": 250, "effective_from": "2026-12-01T00:00:00+00:00", "x": 1}]}
    view = agreement_view(row)
    assert view["rate"] == {"current_bp": 250, "schedule": [{"rate_bp": 250,
                                                              "effective_from": "2026-12-01T00:00:00+00:00"}]}
    assert view["agreement"] == {"version": "v1", "sha256": "a" * 64, "accepted_at": None}
    assert set(view) == {"invitation_id", "display_name", "partnership", "agreement", "rate", "ended_at"}
