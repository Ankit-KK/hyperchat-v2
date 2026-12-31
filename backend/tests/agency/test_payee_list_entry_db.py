"""Migration 0133 on PostgreSQL 17: when the entry payee_verification_bound leaves the list of missing safeguards of agency
payments, and when it comes back."""

import importlib.util
import pathlib

import psycopg
import pytest
from psycopg.types.json import Jsonb

from tests.agency.test_payee_approval_binding_db import ACTION, EVIDENCE, FIELDS, REASON, RECORD, _verified, agencies, \
    approval, call, revocation  # noqa: F401 (agencies: the fixture)
from tests.agency.test_agency_payout_countries_db import _forget_countries  # noqa: F401 (autouse)
from tests.integration import DOMAIN, fixture_db, make_user, requires_db
from tests.stepup.test_stepup_db import CONSUME, verifier  # noqa: F401
from tests.stepup.test_stepup_enforcement_db import approved, mode, set_enforcement  # noqa: F401

pytestmark = requires_db
ENTRY = "payee_verification_bound"
OTHERS = ["payment_evidence", "check_before_transfer", "refund_dispute_reconciliation",
          "financial_recovery_lock"]
_PATH = next((pathlib.Path(__file__).parents[3] / "database/migrations/versions").glob("*_agency_verification_binding.py"))
_SPEC = importlib.util.spec_from_file_location("_binding_migration", _PATH)
M = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(M)
TABLE = "public.agency_payee_verifications"


def installed(function: str) -> str:
    """The newest text, whichever migration wrote it."""
    with fixture_db() as conn:
        return conn.execute("SELECT pg_get_functiondef(%s::regprocedure)", (function,)).fetchone()[0]


def listed(mine: list, *changes, text: str | None = None) -> list:
    """The list as it would be with only `mine`'s verifications and these changes; everything is rolled back. (Other tests
    leave verifications behind that no passkey approved.) `text`: another text of the list function."""
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        conn.execute(f"ALTER TABLE {TABLE} DISABLE TRIGGER USER")
        conn.execute(f"DELETE FROM {TABLE} WHERE agency_id <> ALL(%s::uuid[])", (mine,))
        conn.execute(f"ALTER TABLE {TABLE} ENABLE TRIGGER USER")
        for sql, *args in changes:
            conn.execute(sql, args or None)
        if text:
            conn.execute(text)
        return conn.execute(f"SELECT {M.LIST}").fetchone()[0]


def edited(agency: str, change: str, *args) -> list:
    """The stored row changed behind its approval, by the owner with the guards off."""
    return [(f"ALTER TABLE {TABLE} DISABLE TRIGGER USER",),
            (f"UPDATE {TABLE} SET {change} WHERE agency_id = %s", *args, agency),
            (f"ALTER TABLE {TABLE} ENABLE TRIGGER USER",)]


def by_hand(agency: str, actor: str) -> tuple:
    return (f"INSERT INTO {TABLE} (agency_id, evidence, verified_by, country_code, legal_name, registered_address, "
            "payout_method, account_last4, bank_code) VALUES (%s, '{\"fixture\": true}', %s, 'XP', 'Northwind Talent LLP', "
            "'1 MG Road', 'bank_transfer', '4321', 'HDFC0001234')", agency, actor)


def nested(levels: int) -> str:
    """Evidence whose innermost value is `levels` below the top."""
    return '{"a":' + "[" * (levels - 1) + "1" + "]" * (levels - 1) + "}"


def test_only_this_entry_is_gone_and_agency_payments_stay_closed(mode, agencies):  # noqa: F811
    assert listed(agencies) == OTHERS  # nobody is verified
    _verified(mode, agencies[0], "list-v1")
    assert listed(agencies) == OTHERS
    with fixture_db() as conn, pytest.raises(psycopg.Error) as e:
        conn.execute("INSERT INTO public.agency_finance_switches (switch, enabled, evidence, reason) "
                     "VALUES ('payments', true, '{\"fixture\": true}', 'test')")
    assert e.value.sqlstate == "HC123" and all(x in str(e.value) for x in OTHERS)


def test_the_entry_comes_back_with_the_old_text_and_without_the_trigger(mode, agencies):  # noqa: F811
    _verified(mode, agencies[0], "list-v2")
    back = [ENTRY, *OTHERS]
    assert listed(agencies, (M.OLD_RECORD_SQL,)) == back
    assert listed(agencies, (f"ALTER TABLE {TABLE} DISABLE TRIGGER stepup_actor_guard",)) == back
    assert listed(agencies, (f"DROP TRIGGER stepup_actor_guard ON {TABLE}",)) == back
    # the whole check answers NULL: there is no function to compare
    assert listed(agencies, (f"DROP FUNCTION {M._M.RECORD}",)) == back
    assert listed(agencies) == OTHERS


def test_the_entry_comes_back_for_a_row_its_approval_does_not_cover(mode, agencies):  # noqa: F811
    agency, other = agencies
    _verified(mode, agency, "list-v3")
    someone, back = make_user("list-someone" + DOMAIN, role="admin"), [ENTRY, *OTHERS]
    changes = {f"{k} = %s": v for k, v in {
        "legal_name": "Other LLP", "organization_type": "company", "registration_id": "AAA-1235", "tax_id_type": "PAN",
        "tax_id": "29ABCDE1234F1Z6", "registered_address": "2 MG Road", "payout_method": "wire", "account_last4": "4322",
        "bank_code": "HDFC0001235", "beneficiary_ref": "BEN-2", "reason": "another reason", "verified_by": someone,
        "evidence": Jsonb({**EVIDENCE, "added": True})}.items()}
    for change, value in changes.items():
        assert listed(agencies, *edited(agency, change, value)) == back, change
    assert listed(agencies, *edited(agency, "beneficiary_ref = NULL")) == back
    assert listed(agencies, *edited(agency, "agency_id = %s", other)) == back
    assert listed(agencies, by_hand(other, someone)) == back  # no passkey at all, by the owner's hand


def test_an_approval_of_the_action_alone_under_the_old_text_is_no_proof(mode, agencies):  # noqa: F811
    """As recorded before this migration: the function of then accepts it, and the list does not."""
    agency = agencies[0]
    _, spend = approved(mode, "list-old", ACTION, f"agency:{agency}", {"action": "verify"})
    old = [(M.OLD_RECORD_SQL,), (CONSUME, *spend),
           (RECORD, agency, spend[1], "verify", Jsonb(FIELDS), Jsonb(EVIDENCE), REASON), (installed(M._M.RECORD),)]
    counts = ("DO $$ BEGIN IF NOT (SELECT public.agency_verified(id) FROM public.agencies WHERE id = '" + agency +
              "') THEN RAISE EXCEPTION 'the old row does not count'; END IF; END $$",)
    assert listed(agencies, *old, counts) == [ENTRY, *OTHERS]
    text = installed(M.LIST)
    weaker = M._once(text, text[text.index("AND s.params_hash"):text.index(") END) IS NOT TRUE")], "")
    assert listed(agencies, *old, text=weaker) == OTHERS  # control: without comparing what was approved it would pass


@pytest.mark.parametrize("evidence", ['{"amount": 1.5}', '{"amount": 1e400}', nested(4), nested(5), nested(2000)],
                         ids=["fraction", "huge", "4 levels", "5 levels", "2000 levels"])
def test_evidence_no_passkey_can_approve_keeps_the_entry_without_an_error(verifier, agencies, evidence):  # noqa: F811
    set_enforcement("draft")
    _verified(verifier, agencies[0], "list-canon")
    assert listed(agencies, *edited(agencies[0], "evidence = %s::jsonb", evidence)) == [ENTRY, *OTHERS]


def test_evidence_at_the_deepest_level_a_passkey_can_approve_is_a_proof(verifier, agencies):  # noqa: F811
    set_enforcement("draft")
    agency, evidence = agencies[0], {"a": [[[1]]]}
    _, spend = approved(verifier, "list-deep", ACTION, f"agency:{agency}", approval(FIELDS, "XP", evidence))
    assert call(spend, agency, spend[1], evidence=evidence) == "verified"
    assert listed(agencies) == OTHERS


def test_an_unknown_answer_keeps_the_entry_and_the_two_forbidden_forms_would_lose_it(verifier, agencies):  # noqa: F811
    set_enforcement("draft")
    _verified(verifier, agencies[0], "list-null")
    back, text = [ENTRY, *OTHERS], installed(M.LIST)
    unknown = M._once(text, M.PROVEN, "NULL::boolean")  # the proof of one row
    assert listed(agencies, text=unknown) == back
    assert listed(agencies, text=M._once(M._once(unknown, "AND (NULL", "AND NOT (NULL"), " IS NOT TRUE", "")) == OTHERS
    start, end = text.index("SELECT CASE WHEN") + 16, text.index("THEN '{}'::text[] ELSE")
    whole = text[:start] + " NULL::boolean " + text[end:]  # the check as a whole
    assert listed(agencies, text=whole) == back
    assert listed(agencies, text=M._once(whole, "THEN '{}'::text[] ELSE", "THEN")) == OTHERS


def test_an_unproven_row_that_no_longer_counts_does_not_keep_the_entry(mode, agencies):  # noqa: F811
    agency = agencies[0]
    actor = make_user("list-hand" + DOMAIN, role="admin")
    with fixture_db() as conn:
        sql, *args = by_hand(agency, actor)
        conn.execute(sql, args or None)
    assert listed(agencies) == [ENTRY, *OTHERS]
    moved = ("UPDATE public.agencies SET country_code = 'XQ' WHERE id = %s", agency)
    assert listed(agencies, moved) == OTHERS
    _, spend = approved(mode, "list-revoke", ACTION, f"agency:{agency}", revocation(agency))
    assert call(spend, agency, spend[1], action="revoke", fields={}) == "revoked"
    assert listed(agencies) == OTHERS
    _verified(mode, agency, "list-again")  # a proven one after it
    assert listed(agencies) == OTHERS


def test_the_deployment_query_names_exactly_the_agency_concerned(verifier, agencies):  # noqa: F811
    set_enforcement("draft")
    _verified(verifier, agencies[0], "list-query")
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        sql, *args = by_hand(agencies[1], make_user("list-query-hand" + DOMAIN, role="admin"))
        conn.execute(sql, args or None)
        found = conn.execute(f"SELECT g.id::text {M.UNPROVEN} AND g.id = ANY(%s::uuid[])", (agencies,)).fetchall()
    assert found == [(agencies[1],)]
