"""Security audit run-5 NV5-1: the cutover gate passes only on the LIVE KYC state 'active' with no grace grant and no
eligible creator, and the runbook switches enforcement before anything serves the production API. No database: a
fake connection that answers the gate's three queries."""

import re
from pathlib import Path

import pytest

from etl import kyc_launch_gate

RUNBOOK = Path(__file__).resolve().parents[2] / "docs" / "operations" / "legacy-cutover.md"


class FakeCursor:
    def __init__(self, state, grants, decisions):
        self.state, self.grants, self.decisions, self.last = state, grants, decisions, None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.last = (sql, params)

    def fetchone(self):
        sql = self.last[0]
        if "kyc_enforcement" in sql:
            return (self.state, 3)
        if "kyc_grace_grants" in sql:
            return (self.grants,)
        raise AssertionError(sql)

    def fetchall(self):
        sql, params = self.last
        assert "kyc_donation_decision(id, %s)" in sql and params == (self.state,)  # decided with the live state
        return list(self.decisions.items())


class FakeConn:
    def __init__(self, *args):
        self.cursor_obj = FakeCursor(*args)

    def cursor(self):
        return self.cursor_obj


@pytest.mark.parametrize("state, grants, decisions, ok", [
    ("active", 0, {"kyc_required": 12, "not_active": 3}, True),
    ("draft", 0, {"eligible": 12, "not_active": 3}, False),      # right after the load: migrated creators take money
    ("draft", 0, {"kyc_required": 12}, False),                   # draft is never enough, whatever it would answer
    ("closed", 0, {"kyc_required": 12}, False),
    ("active", 1, {"kyc_required": 12}, False),                  # a grace grant
    ("active", 0, {"eligible": 1, "kyc_required": 11}, False),   # a creator still eligible under the live rule
])
def test_the_gate_passes_only_on_live_active_with_no_grace_and_nobody_eligible(state, grants, decisions, ok):
    passed, lines = kyc_launch_gate.gate(FakeConn(state, grants, decisions))
    assert passed is ok
    assert len(lines) == 3 and all(line.startswith(("PASS", "FAIL")) for line in lines)
    assert f"state={state}" in lines[0]


def test_the_runbook_activates_kyc_before_anything_serves_the_production_api():
    text = RUNBOOK.read_text(encoding="utf-8")
    runbook = text.split("## Runbook", 1)[1]
    assert "The production API stays stopped from step 3 until the step 3a gate passes." in runbook
    step3a, step5 = runbook.index("\n3a. **Switch KYC enforcement to `active`"), runbook.index("\n5. **Reconcile")
    step4 = runbook.index("\n4. **Import the password hashes")
    assert step3a < step4 < step5
    assert "etl.kyc_launch_gate" in runbook[step3a:step4]
    start = runbook.index("Only now start the production API, and sign in with a migrated account.")
    assert start > step5  # the first API start comes after the gate
    assert not re.search(r"\n5a\. ", text) and "(and 5a)" not in text  # the old order is gone


def test_the_runbook_lists_the_f12r_re_evaluation_before_the_window():
    runbook = RUNBOOK.read_text(encoding="utf-8").split("## Runbook", 1)[1]
    before = runbook.split("**Before the window (checklist).**", 1)[1].split("\n1. **Freeze", 1)[0]
    assert "F12-R re-evaluation" in before and "before step 4 runs" in before
