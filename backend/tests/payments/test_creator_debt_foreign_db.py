"""Migration 0125 on PostgreSQL: a donation in another currency beside a reserve, a deduction and debts. In a file of its own
because the clean-up of the settlement evidence runs after every test of the file that imports it."""

import pytest

from tests.integration import requires_db
from tests.payments.receipt_standin import test_only_receipts_count_as_verified  # noqa: F401 (the fixture)
from tests.payments.test_creator_debt_records_db import _ready, new, owner  # noqa: F401 (the fixtures)
from tests.payments.test_ledger_fx_settlement_db import _clean_fx, _rzp_usd, _settled_line  # noqa: F401 (_clean_fx: autouse)
from tests.payments.test_ledger_fx_shares_db import _clean_shares, _final  # noqa: F401 (_clean_shares: autouse)
from tests.payments.test_ledger_payout_db import drop_alerts, rule  # noqa: F401 (the fixtures)
from tests.payments.test_ledger_settlement_db import _clean  # noqa: F401 (autouse)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active", "drop_alerts",
                                                   "test_only_receipts_count_as_verified")]


def test_a_foreign_donation_with_a_reserve_a_deduction_and_a_debt(new):  # noqa: F811
    """100.00 USD: INR 8,907.40 at checkout, INR 8,899.00 in the settlement. Only the second figure is held, paid or owed."""
    c = new()
    c.did["U"], c.pid["U"] = _rzp_usd(c.sid)
    c.status["U"] = "approved"
    c.fix(3000)
    assert c.money() == (0, 0, 0) and c.build() == "nothing_payable"  # no settlement yet
    _settled_line(None, c.pid["U"], 889900)  # stored as the settlement sync does, without a file import
    assert _final(c.did["U"]) == "final" and c.money() == (3000, 0, 5899)
    assert c.pay() == 5899 and c.parts() == ({"U": 5899}, {"U": 3000})
    c.adj("X", -4000)
    assert c.money() == (0, 0, -1000)
    c.don("D", 500)
    assert c.stands() == (-500, {}, None)
    c.mod("D", False)
    assert c.stands() == (-1000, {("D", "X"): 500}, None)
    c.mod("U", False)  # what was paid of it counts, the 3,000 that were held do not
    assert c.stands() == (-4000, {("D", "X"): 500, ("U", "X"): 3000}, None)
    assert c.build() == "carried_forward"
    c.mod("U", True)
    assert c.stands() == (-1000, {("D", "X"): 500}, None)
