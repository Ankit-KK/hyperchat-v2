"""The kind of an adjustment (migration 0125): required, except beside the write-off a deduction decides on. No database."""
import pytest
from pydantic import ValidationError

from app.routers.ledger_creator_reserves import AdjustmentIn


@pytest.mark.parametrize("more,refused", [
    ({"amount_inr_paise": 100}, True), ({"amount_inr_paise": 100, "kind": None}, True), ({"amount_inr_paise": -100}, True),
    ({"amount_inr_paise": 100, "kind": "write_off"}, False), ({"amount_inr_paise": -100, "resolves": 1}, False)])
def test_the_kind_may_only_be_left_out_beside_the_write_off_it_decides_on(more, refused):
    """A write-off without its kind never becomes an ordinary credit."""
    body = {"reason": "test: a decision", "evidence_ref": "ticket", "evidence_sha256": "a" * 64, **more}
    if refused:
        with pytest.raises(ValidationError, match="kind is required"):
            AdjustmentIn(**body)
    else:
        assert AdjustmentIn(**body).kind == more.get("kind", "adjustment")
