"""Partner Program 11.16: the request rules and the refusal map, without a database."""

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.agency.termination import REFUSALS, STATES, DecisionIn, RequestIn, refusal

MIGRATION = next((Path(__file__).resolve().parents[3] / "database" / "migrations" / "versions").glob(
    "0120_agency_termination_requests.py"))
SUCCESS = {"requested", "withdrawn", "approved", "refused"}


def test_a_reason_is_optional_trimmed_and_blank_means_none():
    assert RequestIn().reason is None and RequestIn(reason="  ").reason is None
    assert RequestIn(reason="  We want out ").reason == "We want out"
    assert RequestIn(reason="line one\nline two").reason == "line one\nline two"


@pytest.mark.parametrize("data", [{"reason": "x" * 501}, {"reason": 5}, {"reason": "a\x07b"}, {"other": 1}])
def test_a_bad_reason_is_refused(data):
    with pytest.raises(ValidationError):
        RequestIn(**data)


def test_a_decision_needs_a_one_line_note():
    assert DecisionIn(note="  agreed ").note == "agreed"
    for data in ({}, {"note": ""}, {"note": "  "}, {"note": "x" * 501}, {"note": "a\nb"}, {"note": "ok", "x": 1}):
        with pytest.raises(ValidationError):
            DecisionIn(**data)


def test_every_answer_a_definer_can_give_has_a_refusal_or_is_a_success():
    sql = MIGRATION.read_text(encoding="utf-8")
    answers = set(re.findall(r"RETURN(?: QUERY SELECT)? '([a-z_]+)'", sql)) | set(
        re.findall(r"SELECT '([a-z_]+)'::text", sql))
    assert answers >= {"not_authorized", "not_found", "not_requestable", "already_open", "not_open", "bad_request",
                       "reason_required", "not_full", "requested", "withdrawn", "approved", "refused"}
    assert answers - SUCCESS <= set(REFUSALS), answers - SUCCESS - set(REFUSALS)
    for code, (status, message, reason) in REFUSALS.items():
        assert 400 <= status < 500 and message and reason
    assert refusal("something_else").status == 400  # an unknown answer is a bad request, never a 500


def test_the_states_are_the_databases():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert re.search(r"state IN \('open', 'withdrawn', 'approved', 'refused', 'closed'\)", sql)
    assert STATES == ("open", "withdrawn", "approved", "refused", "closed")
