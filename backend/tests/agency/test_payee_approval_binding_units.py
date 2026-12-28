"""What the passkey for a payee verification covers, as the route works it out (no database)."""

import hashlib
import importlib.util
import pathlib

import pytest

from app.alerts import DB_ONLY_KINDS, KINDS, RECORDED_KINDS
from app.routers import agency_portal
from app.routers.agency_portal import PAYEE_FIELDS, VerificationIn, verification_params
from app.stepup.canonical import CanonicalError, canonical_json

FULL = {"legal_name": "Northwind Talent LLP", "organization_type": "llp", "registration_id": "AAA-1234",
        "tax_id_type": "GSTIN", "tax_id": "29ABCDE1234F1Z5", "registered_address": "1 MG Road, Bengaluru",
        "payout_method": "bank_transfer", "account_last4": "4321", "bank_code": "HDFC0001234",
        "beneficiary_ref": "BEN-1"}
NOTE = "Registration certificate, 2026-12-05"


def params(fields=FULL, evidence=None, reason=None, country="IN", action="verify"):
    return verification_params(VerificationIn(action=action, fields=fields, evidence=evidence or {"note": NOTE},
                                              reason=reason), country)


def test_every_payee_field_the_country_the_reason_and_the_evidence_are_covered():
    assert set(FULL) == set(PAYEE_FIELDS)
    out = params(reason="checked")
    assert out == {"action": "verify", "country_code": "IN", **FULL, "reason": "checked",
                   "evidence_sha256": hashlib.sha256(('{"note":"' + NOTE + '"}').encode()).hexdigest()}
    base = canonical_json(params())
    changed = [params({**FULL, k: v + "X"}) for k, v in FULL.items()] + [
        params({k: v for k, v in FULL.items() if k != "beneficiary_ref"}), params(evidence={"note": NOTE + "."}),
        params(evidence={"note": NOTE, "more": 1}), params(reason="other"), params(country="US")]
    texts = [canonical_json(p) for p in changed]
    assert base not in texts and len(set(texts)) == len(texts)


def test_the_browser_and_the_api_hash_the_evidence_alike():
    """The same constant is in frontend/apps/admin/lib/funds.test.ts."""
    assert params(evidence={"note": 'Zertifikat "ä" \\ 日本 😀'})["evidence_sha256"] == \
        "a3fcb9a3b1348b09f7437ab46a7bf04258b22330eb6680d7a1a9a6ea228c899a"


def test_values_are_covered_as_the_database_stores_them():
    spaced = params({**FULL, "legal_name": "  Northwind Talent LLP "}, reason="  ")
    assert spaced == params() and spaced["reason"] is None  # btrim'd columns
    assert params({**FULL, "bank_code": " HDFC0001234"})["bank_code"] == " HDFC0001234"  # stored as sent: refused there
    assert params({"legal_name": "A"})["beneficiary_ref"] is None  # absent, never an empty text


def test_a_revocation_covers_its_reason_and_evidence():
    body = VerificationIn(action="revoke", evidence={"note": NOTE}, reason=" closed ")
    assert verification_params(body, "IN", "v1") == {
        "action": "revoke", "reason": "closed", "evidence_sha256": params()["evidence_sha256"], "verification_id": "v1"}
    assert params({}, reason="closed", action="revoke") != params({}, reason="other", action="revoke")
    with pytest.raises(CanonicalError):
        params({}, reason="a\nb", action="revoke")


@pytest.mark.parametrize("bad", [
    dict(fields={"legal_name": "A", "account_number": "123456789012"}), dict(fields={**FULL, "legal_name": "a\nb"}),
    dict(fields={**FULL, "legal_name": "x" * 513}), dict(evidence={"note": "a\x00b"}), dict(evidence={"n": 1.5}),
    dict(evidence={"note": "\ud800"}), dict(evidence={"Note": "x"}), dict(evidence={"note": "x" * 4097}),
    dict(reason="a\tb")])
def test_what_cannot_be_approved_is_refused_before_anybody_is_asked(bad):
    with pytest.raises(CanonicalError):
        params(**bad)


LONG = ["123456789", "1234 5678 9012", "123-456-789", "acct123456789012x", "A/C 5010 0123 4567 89"]
SHORT = ["12345678", "560001 2026", "2026-12-05 2026-12-06", "98765 43210", "BEN-1", "0" + "a1" * 31 + "9"]


@pytest.mark.parametrize("long", LONG)
def test_a_long_number_is_refused_before_anybody_is_asked_and_never_repeated(long):
    changes = [dict(fields={**FULL, k: long}) for k in
               ("legal_name", "organization_type", "registered_address", "beneficiary_ref")]
    changes += [dict(reason=long), dict(evidence={"note": long}), dict(evidence={"a": [{"b": f"see {long}"}]})]
    changes += [dict(fields={}, action="revoke", **c) for c in changes[4:]]
    for change in changes:
        with pytest.raises(CanonicalError) as refused:
            params(**change)
        assert long not in str(refused.value), change
    with pytest.raises(CanonicalError):
        params(evidence={"n": 2**53 - 1})  # a number, not only a text


@pytest.mark.parametrize("short", SHORT)
def test_dates_short_numbers_and_the_hash_of_a_document_pass(short):
    assert params({**FULL, "registered_address": short}, evidence={"note": short}, reason=short)
    assert params(evidence={"documents": ["123456789" + "0" * 55, "ab" * 32]})  # SHA-256


def test_tax_and_registration_numbers_may_be_long():
    out = params({**FULL, "tax_id": "123456789012", "registration_id": "1234 5678 9012"})
    assert out["tax_id"] == "123456789012" and out["registration_id"] == "1234 5678 9012"


def test_the_api_and_the_migration_have_the_same_rule_and_the_alert_is_the_databases():
    path = next((pathlib.Path(__file__).parents[3] / "database/migrations/versions").glob(
        "*_agency_verification_binding.py"))
    spec = importlib.util.spec_from_file_location("_binding_rule", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert (m.LONG_NUMBER, m.SHA256, m.FREE_TEXT) == (
        agency_portal.LONG_NUMBER.pattern, agency_portal.SHA256.pattern, agency_portal._FREE_TEXT)
    assert m.ALERT_KIND in KINDS and m.ALERT_KIND in DB_ONLY_KINDS and m.ALERT_KIND not in RECORDED_KINDS


def test_the_signed_text_still_takes_no_string_over_512():
    assert params(evidence={"note": "x" * 1000})  # only its hash is signed
    with pytest.raises(CanonicalError):
        canonical_json({"a": "x" * 513})
