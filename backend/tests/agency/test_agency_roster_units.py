"""Partner Program 11.12: the roster's SQL exposes exactly its documented fields, and nothing financial."""

import re

from app.agency.roster import FIELDS, ROSTER_SQL


def test_the_roster_selects_exactly_its_fields():
    aliases = set(re.findall(r"AS (\w+)", ROSTER_SQL.split("FROM public.agency_affiliations")[0]))
    assert aliases == FIELDS


def test_the_roster_reads_no_money_kyc_or_reason_column():
    for word in ("donation", "amount", "ledger", "commission", "rate", "kyc", "reason", "note", "match_result",
                 "email", "mobile"):
        assert word not in ROSTER_SQL.lower(), word


def test_a_row_still_in_review_or_refused_is_never_named_or_described():
    # once for the name, once for the onboarding state
    assert ROSTER_SQL.count("f.state IN ('needs_admin_review', 'refused')") == 2
