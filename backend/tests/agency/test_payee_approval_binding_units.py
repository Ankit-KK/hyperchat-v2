"""SR-C1-1: what the passkey for a payee verification covers, as the route works it out (no database)."""

import hashlib

import pytest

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


def test_the_signed_text_still_takes_no_string_over_512():
    assert params(evidence={"note": "x" * 1000})  # only its hash is signed
    with pytest.raises(CanonicalError):
        canonical_json({"a": "x" * 513})
