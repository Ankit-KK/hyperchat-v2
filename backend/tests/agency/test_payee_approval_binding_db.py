"""Migration 0133 on PostgreSQL 17: the passkey for an agency's payee verification covers exactly the
administrator, agency, action, payee details and evidence recorded. The first tests call the database function directly,
with real grants; the last ones go through the route. Both enforcement states where it says
`mode`."""

import hashlib
import json
import threading

import psycopg
import pytest
from psycopg.types.json import Jsonb

from app.routers.agency_portal import PAYEE_FIELDS, VerificationIn, verification_params
from app.stepup.canonical import CanonicalError, canonical_json, sha256_hex
from tests.agency.test_agency_commission_rates_db import admin
from tests.agency.test_agency_invoicing_db import partner
from tests.agency.test_agency_payout_countries_db import _forget_countries, country, relocate  # noqa: F401
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.integration import DOMAIN, db, fixture_db, make_user, requires_db
from tests.stepup.test_sec_a_f_db import GRANT
from tests.stepup.test_stepup_db import CONSUME, approver, grant, verifier  # noqa: F401
from tests.stepup.test_stepup_enforcement_db import approved, mode, set_enforcement  # noqa: F401

pytestmark = requires_db
ACTION = "agency.verification.record"
REFUSED = psycopg.errors.InsufficientPrivilege
RECORD = "SELECT * FROM public.agency_verification_record(%s, %s, %s, %s, %s, %s)"
FIELDS = {"legal_name": "Northwind Talent LLP", "organization_type": "llp", "registration_id": "AAA-1234",
          "tax_id_type": "GSTIN", "tax_id": "29ABCDE1234F1Z5", "registered_address": "1 MG Road, Bengaluru",
          "payout_method": "bank_transfer", "account_last4": "4321", "bank_code": "HDFC0001234",
          "beneficiary_ref": "BEN-1"}
OTHER = {"legal_name": "Northwind Talents LLP", "organization_type": "company", "registration_id": "AAA-1235",
         "tax_id_type": "PAN", "tax_id": "29ABCDE1234F1Z6", "registered_address": "2 MG Road, Bengaluru",
         "payout_method": "wire", "account_last4": "4322", "bank_code": "HDFC0001235", "beneficiary_ref": "BEN-2"}
EVIDENCE = {"documents": ["kyb-cert.pdf"], "reviewer_note": "matched \"registry\" ä 日本 😀 \\",
            "pages": 12, "in_person": True, "expires": None, "check": {"source": "registry", "hits": [1, 2]}}
REASON = "checked in person"


def approval(fields: dict, code: str, evidence: dict = EVIDENCE, reason: str | None = REASON) -> dict:
    return verification_params(VerificationIn(action="verify", fields=fields, evidence=evidence, reason=reason), code)


def revocation(agency: str, evidence: dict = EVIDENCE, reason: str = REASON) -> dict:
    """The approval of a revocation of the agency's newest verification, as an administrator sees it now."""
    with fixture_db() as conn:
        current = conn.execute("SELECT id::text FROM public.agency_payee_verifications WHERE agency_id = %s "
                               "ORDER BY verified_at DESC, id DESC LIMIT 1", (agency,)).fetchone()[0]
    return verification_params(VerificationIn(action="revoke", evidence=evidence, reason=reason), None, current)


@pytest.fixture
def agencies():
    """Two active agencies in an enabled country."""
    with fixture_db() as conn:
        ids = [conn.execute("INSERT INTO public.agencies (name, country_code) VALUES (%s, 'XP') RETURNING id::text",
                            (f"Payee binding {n}",)).fetchone()[0] for n in (1, 2)]
    country("XP", True, ("INR",))
    yield ids
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.agency_payee_verifications DISABLE TRIGGER USER")
        conn.execute("DELETE FROM public.agency_payee_verifications WHERE agency_id = ANY(%s::uuid[])", (ids,))
        conn.execute("ALTER TABLE public.agency_payee_verifications ENABLE TRIGGER USER")
        conn.execute("DELETE FROM public.agencies WHERE id = ANY(%s::uuid[])", (ids,))


def rows(agency: str) -> list:
    with fixture_db() as conn:
        return conn.execute("SELECT action, verified_by::text FROM public.agency_payee_verifications "
                            "WHERE agency_id = %s ORDER BY verified_at", (agency,)).fetchall()


def spent(g: dict) -> bool:
    with fixture_db() as conn:
        return conn.execute("SELECT consumed_at IS NOT NULL FROM public.stepup_grants WHERE id = %s",
                            (g["grant_id"],)).fetchone()[0]


def call(spend: tuple | None, agency: str, actor: str, *, action="verify", fields=FIELDS, evidence=EVIDENCE,
         reason=REASON) -> str:
    """The API role's transaction: consume the grant, call the function, COMMIT whatever it answered."""
    with db() as conn, conn.transaction():
        if spend:
            assert conn.execute(CONSUME, spend).fetchone()[0] == "ok"
        return conn.execute(RECORD, (agency, actor, action, Jsonb(fields), Jsonb(evidence), reason)).fetchone()[0]


def test_the_exact_details_pass_once_and_never_again(mode, agencies):  # noqa: F811
    agency = agencies[0]
    g, spend = approved(mode, "payee-once", ACTION, f"agency:{agency}", approval(FIELDS, "XP"))
    assert call(spend, agency, spend[1]) == "verified"
    assert rows(agency) == [("verified", spend[1])] and spent(g)
    with fixture_db() as conn:  # the record names the passkey that proves it (0117)
        assert conn.execute("SELECT actor_user_id::text FROM public.stepup_actor_records WHERE grant_id = %s AND "
                            "source_table = 'agency_payee_verifications'", (g["grant_id"],)).fetchall() == [(spend[1],)]
    with db() as conn:
        assert conn.execute(CONSUME, spend).fetchone()[0] == "consumed"  # a replay
    assert rows(agency) == [("verified", spend[1])]


def test_one_approval_writes_one_record_even_in_its_own_transaction(mode, agencies):  # noqa: F811
    agency = agencies[0]
    g, spend = approved(mode, "payee-twice", ACTION, f"agency:{agency}", approval(FIELDS, "XP"))
    args = (agency, spend[1], "verify", Jsonb(FIELDS), Jsonb(EVIDENCE), REASON)
    with pytest.raises(REFUSED, match="step-up"), db() as conn, conn.transaction():
        assert conn.execute(CONSUME, spend).fetchone()[0] == "ok"
        assert conn.execute(RECORD, args).fetchone()[0] == "verified"
        conn.execute(RECORD, args)
    assert rows(agency) == [] and not spent(g)


def test_any_other_detail_agency_or_administrator_is_refused(mode, agencies):  # noqa: F811
    """One approval, every change to it: refused, nothing written, the approval unspent. Then the exact match passes."""
    agency, other = agencies
    assert set(OTHER) == set(FIELDS) == set(PAYEE_FIELDS)
    g, spend = approved(mode, "payee-exact", ACTION, f"agency:{agency}", approval(FIELDS, "XP"))
    actor, someone = spend[1], make_user("payee-someone" + DOMAIN, role="admin")
    changes = [dict(fields={**FIELDS, k: v}) for k, v in OTHER.items()]
    changes += [dict(fields={k: v for k, v in FIELDS.items() if k != "beneficiary_ref"}),
                dict(evidence={**EVIDENCE, "documents": ["other.pdf"]}), dict(evidence={**EVIDENCE, "added": True}),
                dict(reason="another reason"), dict(reason=None), dict(agency=other)]
    for change in changes:
        with pytest.raises(REFUSED, match="step-up"):
            call(spend, change.pop("agency", agency), actor, **change)
        assert rows(agency) == rows(other) == [] and not spent(g), change
    with pytest.raises(REFUSED, match="not the one who gave the passkey"):
        call(spend, agency, someone)
    relocate(agency, "XQ")  # the agency's country changed after the approval
    country("XQ", True, ("INR",))
    with pytest.raises(REFUSED, match="step-up"):
        call(spend, agency, actor)
    relocate(agency, "XP")
    assert rows(agency) == [] and not spent(g)
    # spaces around a value are trimmed by the database, so this is the same record
    assert call(spend, agency, actor, fields={**FIELDS, "legal_name": f" {FIELDS['legal_name']}  "}) == "verified"
    assert rows(agency) == [("verified", actor)]


def test_an_approval_that_names_the_action_alone_is_refused(mode, agencies):  # noqa: F811
    agency = agencies[0]
    for params in ({"action": "verify"}, {"action": "revoke"}):
        g, spend = approved(mode, f"payee-old-{params['action']}", ACTION, f"agency:{agency}", params)
        with pytest.raises(REFUSED, match="step-up"):
            call(spend, agency, spend[1])
        assert rows(agency) == [] and not spent(g)
    _verified(mode, agency, "payee-old-v")
    g, spend = approved(mode, "payee-old-r", ACTION, f"agency:{agency}", {"action": "revoke"})
    with pytest.raises(REFUSED, match="step-up"):
        call(spend, agency, spend[1], action="revoke", fields={})
    assert [a for a, _ in rows(agency)] == ["verified"] and not spent(g)


def _verified(v, agency: str, name: str) -> None:
    _, spend = approved(v, name, ACTION, f"agency:{agency}", approval(FIELDS, "XP"))
    assert call(spend, agency, spend[1]) == "verified"


def test_a_revocation_is_approved_for_exactly_its_reason_and_evidence_once(mode, agencies):  # noqa: F811
    agency, other = agencies
    _verified(mode, agency, "payee-rev-v1")
    _verified(mode, other, "payee-rev-v2")
    g, spend = approved(mode, "payee-rev", ACTION, f"agency:{agency}", revocation(agency))
    actor, someone = spend[1], make_user("payee-rev-someone" + DOMAIN, role="admin")
    verified = rows(agency)
    for change in (dict(reason="another reason"), dict(evidence={**EVIDENCE, "documents": ["other.pdf"]}),
                   dict(evidence={"note": "none"}), dict(agency=other)):
        with pytest.raises(REFUSED, match="step-up"):
            call(spend, change.pop("agency", agency), actor, action="revoke", fields={}, **change)
        assert rows(agency) == verified and len(rows(other)) == 1 and not spent(g), change
    with pytest.raises(REFUSED, match="not the one who gave the passkey"):
        call(spend, agency, someone, action="revoke", fields={})
    with pytest.raises(REFUSED, match="step-up"):  # nor does it verify anything
        call(spend, agency, actor)
    assert call(spend, agency, actor, action="revoke", fields={}, reason=f" {REASON} ") == "revoked"
    assert rows(agency) == [*verified, ("revoked", actor)] and spent(g)
    with db() as conn:
        assert conn.execute(CONSUME, spend).fetchone()[0] == "consumed"  # a replay


def test_a_revocation_never_ends_a_verification_recorded_after_its_approval(mode, agencies):  # noqa: F811
    agency = agencies[0]
    _verified(mode, agency, "payee-seen")
    g, spend = approved(mode, "payee-seen-r", ACTION, f"agency:{agency}", revocation(agency))
    _verified(mode, agency, "payee-unseen")  # another administrator recorded a new one
    with pytest.raises(REFUSED, match="step-up"):
        call(spend, agency, spend[1], action="revoke", fields={})
    assert [a for a, _ in rows(agency)] == ["verified", "verified"] and not spent(g)
    _, spend = approved(mode, "payee-seen-r2", ACTION, f"agency:{agency}", revocation(agency))
    assert call(spend, agency, spend[1], action="revoke", fields={}) == "revoked"
    _verified(mode, agency, "payee-again")  # nor does the old approval end a later one
    with pytest.raises(REFUSED, match="step-up"):
        call((g["grant_id"], *approved_as(g)), agency, approved_as(g)[0], action="revoke", fields={})
    assert [a for a, _ in rows(agency)] == ["verified", "verified", "revoked", "verified"]


def approved_as(g: dict) -> tuple:
    """The stepup_consume arguments of a grant that is still unspent."""
    with fixture_db() as conn:
        return conn.execute("SELECT user_id::text, session_id::text, action, target, params_hash FROM "
                            "public.stepup_grants WHERE id = %s", (g["grant_id"],)).fetchone()


def test_a_revocation_waiting_for_a_new_verification_is_refused(verifier, agencies):  # noqa: F811
    """The race: the new verification is being recorded, and holds the agency's locks, when the revocation starts."""
    set_enforcement("draft")
    agency, result = agencies[0], {}
    _verified(verifier, agency, "payee-race-v1")
    g, spend = approved(verifier, "payee-race-r", ACTION, f"agency:{agency}", revocation(agency))
    _, new = approved(verifier, "payee-race-v2", ACTION, f"agency:{agency}", approval(FIELDS, "XP"))
    done = threading.Event()

    def revoke():
        try:
            result["value"] = call(spend, agency, spend[1], action="revoke", fields={})
        except REFUSED as exc:
            result["refused"] = str(exc)
        done.set()

    worker = threading.Thread(target=revoke)
    with db() as conn, conn.transaction():
        assert conn.execute(CONSUME, new).fetchone()[0] == "ok"
        assert conn.execute(RECORD, (agency, new[1], "verify", Jsonb(FIELDS), Jsonb(EVIDENCE), REASON)
                            ).fetchone()[0] == "verified"
        worker.start()
        assert not done.wait(1.5), "the revocation did not wait"
    worker.join(10)
    assert "step-up" in result.get("refused", ""), result
    assert [a for a, _ in rows(agency)] == ["verified", "verified"] and not spent(g)


STRICTER = pytest.mark.parametrize("level", [psycopg.IsolationLevel.REPEATABLE_READ,
                                             psycopg.IsolationLevel.SERIALIZABLE], ids=lambda x: x.name)
NEEDS_DEFAULT = psycopg.errors.InvalidTransactionState


@STRICTER
def test_at_a_stricter_isolation_level_nothing_is_recorded_or_ended(mode, agencies, level):  # noqa: F811
    """Both actions, as the API role with an approval that matches. The same approval passes at the
    default level, so the level alone was refused."""
    agency = agencies[0]

    def refused(spend: tuple, action: str, fields: dict) -> None:
        with db() as conn:
            conn.isolation_level = level
            with pytest.raises(NEEDS_DEFAULT, match="READ COMMITTED"), conn.transaction():
                assert conn.execute(CONSUME, spend).fetchone()[0] == "ok"
                conn.execute(RECORD, (agency, spend[1], action, Jsonb(fields), Jsonb(EVIDENCE), REASON))

    g, spend = approved(mode, "payee-level-v", ACTION, f"agency:{agency}", approval(FIELDS, "XP"))
    refused(spend, "verify", FIELDS)
    assert rows(agency) == [] and not spent(g)
    assert call(spend, agency, spend[1]) == "verified"
    g, spend = approved(mode, "payee-level-r", ACTION, f"agency:{agency}", revocation(agency))
    refused(spend, "revoke", {})
    assert [a for a, _ in rows(agency)] == ["verified"] and not spent(g)
    assert call(spend, agency, spend[1], action="revoke", fields={}) == "revoked"


@STRICTER
def test_a_transaction_older_than_a_new_verification_cannot_end_it(verifier, agencies, level):  # noqa: F811
    """The revoking transaction fixes its view, then a new verification commits: the revocation is refused."""
    set_enforcement("draft")
    agency = agencies[0]
    _verified(verifier, agency, "payee-old-view-v1")
    g, spend = approved(verifier, "payee-old-view-r", ACTION, f"agency:{agency}", revocation(agency))
    _, new = approved(verifier, "payee-old-view-v2", ACTION, f"agency:{agency}", approval(FIELDS, "XP"))
    with db() as conn:
        conn.isolation_level = level
        with pytest.raises(NEEDS_DEFAULT, match="READ COMMITTED"), conn.transaction():
            conn.execute("SELECT 1")  # its first statement: the view is fixed here
            assert call(new, agency, new[1]) == "verified"  # another connection, committed
            assert conn.execute(CONSUME, spend).fetchone()[0] == "ok"
            conn.execute(RECORD, (agency, spend[1], "revoke", Jsonb({}), Jsonb(EVIDENCE), REASON))
    assert [a for a, _ in rows(agency)] == ["verified", "verified"] and not spent(g)


UNUSUAL = [
    {"n": 2**53 - 1, "minus": -7, "zero": 0}, {"a": {"b": {"c": ["x", {}]}}, "empty": [], "text": ""},
    {"t": "\u2028 \x7f \u00e9 e\u0301 \u202e \U0001f600 / <b> \"q\" \\n"}, {"b": 1, "a": 2, "a_b": 3, "a0": 4},
    {"list": [None, True, False, [1, [2]]]}]


def params_sha(evidence: dict) -> str:
    """The evidence's hash as verification_params works it out, also for evidence it refuses for its length."""
    return sha256_hex(canonical_json(evidence, max_string=4096))


@pytest.mark.parametrize("evidence", UNUSUAL)
def test_unusual_evidence_has_the_same_hash_in_the_api_and_the_database(verifier, agencies, evidence):  # noqa: F811
    set_enforcement("draft")
    with fixture_db() as conn:
        assert conn.execute("SELECT public.stepup_params_hash(%s)", (Jsonb(evidence),)).fetchone()[0] == \
            params_sha(evidence)
    if evidence.get("n") == 2**53 - 1:  # hashed alike, but as long as an account number: only a shorter one is recorded
        evidence = {**evidence, "n": 2**26 - 1}
    params = approval(FIELDS, "XP", evidence)
    _, spend = approved(verifier, "payee-odd", ACTION, f"agency:{agencies[0]}", params)
    assert call(spend, agencies[0], spend[1], evidence=evidence) == "verified"


def test_evidence_the_two_would_hash_differently_is_refused(verifier, agencies):  # noqa: F811
    """1e-7 is 1e-07 to Python and 0.0000001 to PostgreSQL. The API refuses such a number itself; if it
    did not, the database would refuse the approval and record nothing."""
    set_enforcement("draft")
    evidence = {"n": 1e-7}
    with pytest.raises(CanonicalError):
        approval(FIELDS, "XP", evidence)
    wrong = hashlib.sha256(json.dumps(evidence, separators=(",", ":")).encode()).hexdigest()
    g, spend = approved(verifier, "payee-float", ACTION, f"agency:{agencies[0]}",
                        {**approval(FIELDS, "XP"), "evidence_sha256": wrong})
    with pytest.raises(REFUSED, match="step-up"):
        call(spend, agencies[0], spend[1], evidence=evidence)
    assert rows(agencies[0]) == [] and not spent(g)


LONG = ["123456789", "1234 5678 9012", "123-456-789", "acct123456789012x"]


@pytest.mark.parametrize("long", LONG)
def test_the_database_refuses_a_long_number_itself(verifier, agencies, long):  # noqa: F811
    """Whatever the API lets through: refused before the passkey is taken, for a verification and for a revocation."""
    set_enforcement("draft")
    agency = agencies[0]
    free = ("legal_name", "organization_type", "registered_address", "beneficiary_ref")
    changes = [dict(fields={**FIELDS, k: long}) for k in free]
    changes += [dict(reason=long), dict(evidence={"note": long}), dict(evidence={"a": [{"b": long}]}),
                dict(evidence={"n": 2**53 - 1})]
    g, spend = approved(verifier, "payee-long", ACTION, f"agency:{agency}", approval(FIELDS, "XP"))
    for change in changes:
        assert call(None, agency, spend[1], **change) == "bad_request", change
    assert rows(agency) == [] and not spent(g)
    assert call(spend, agency, spend[1]) == "verified"
    for change in changes[4:]:
        assert call(None, agency, spend[1], action="revoke", fields={}, **change) == "bad_request", change
    assert rows(agency) == [("verified", spend[1])]


@pytest.mark.parametrize("short", ["12345678", "560001 2026", "2026-12-05 2026-12-06", "98765 43210"])
def test_dates_short_numbers_hashes_and_long_tax_numbers_are_recorded(verifier, agencies, short):  # noqa: F811
    set_enforcement("draft")
    fields = {**FIELDS, "registered_address": short, "tax_id": "123456789012", "registration_id": "1234 5678 9012"}
    evidence = {"note": short, "documents": ["123456789" + "0" * 55]}
    _, spend = approved(verifier, "payee-short", ACTION, f"agency:{agencies[0]}",
                        approval(fields, "XP", evidence, short))
    assert call(spend, agencies[0], spend[1], fields=fields, evidence=evidence, reason=short) == "verified"


KIND = "agency_payee_changed"


def notices(agency: str) -> list[dict]:
    with fixture_db() as conn:
        found = conn.execute("SELECT source, severity, message, context FROM public.system_alerts WHERE "
                             "context ->> 'kind' = %s AND context ->> 'agency_id' = %s ORDER BY created_at, id",
                             (KIND, agency)).fetchall()
    assert all(r[:3] == ("admin", "error", KIND) for r in found)
    return [r[3] for r in found]


def events(agency: str) -> list[str]:
    with fixture_db() as conn:
        return [r[0] for r in conn.execute("SELECT id::text FROM public.agency_payee_verifications WHERE agency_id = %s "
                                           "ORDER BY verified_at, id", (agency,)).fetchall()]


def test_every_later_verification_writes_one_alert_with_ids_and_field_names_only(mode, agencies):  # noqa: F811
    agency, other = agencies
    _verified(mode, agency, "payee-first")
    _verified(mode, other, "payee-first-other")
    assert notices(agency) == notices(other) == []  # the first one changes nothing
    changed = {**FIELDS, "account_last4": "9876", "beneficiary_ref": "BEN-77"}
    _, spend = approved(mode, "payee-second", ACTION, f"agency:{agency}", approval(changed, "XP"))
    assert call(spend, agency, spend[1], fields=changed) == "verified"
    first, second = events(agency)
    want = {"kind": KIND, "agency_id": agency, "verification_id": second, "previous_verification_id": first,
            "changed": "account_last4,beneficiary_ref"}
    assert notices(agency) == [want] and notices(other) == []
    # revoked first, then other details: the same alert, against the last details that were verified
    _, spend = approved(mode, "payee-third-r", ACTION, f"agency:{agency}", revocation(agency))
    assert call(spend, agency, spend[1], action="revoke", fields={}) == "revoked"
    assert notices(agency) == [want]  # a revocation is no new verification
    less = {k: v for k, v in changed.items() if k != "beneficiary_ref"}
    _, spend = approved(mode, "payee-third", ACTION, f"agency:{agency}", approval(less, "XP"))
    assert call(spend, agency, spend[1], fields=less) == "verified"
    third = {**want, "verification_id": events(agency)[-1], "previous_verification_id": second,
             "changed": "beneficiary_ref"}
    assert notices(agency) == [want, third]
    _, spend = approved(mode, "payee-same", ACTION, f"agency:{agency}", approval(less, "XP"))
    assert call(spend, agency, spend[1], fields=less) == "verified"
    assert notices(agency)[2]["changed"] == "none" and len(notices(agency)) == 3


def test_a_refused_verification_writes_no_alert_and_no_alert_means_no_verification(verifier, agencies):  # noqa: F811
    set_enforcement("draft")
    agency = agencies[0]
    _verified(verifier, agency, "payee-pair")
    g, spend = approved(verifier, "payee-pair-2", ACTION, f"agency:{agency}", approval(OTHER, "XP"))
    assert call(None, agency, spend[1], fields=OTHER) == "step_up_required"
    with pytest.raises(REFUSED, match="step-up"):
        call(spend, agency, spend[1], fields=FIELDS)
    assert notices(agency) == [] and len(rows(agency)) == 1
    with fixture_db() as conn:
        conn.execute(f"ALTER TABLE public.system_alerts ADD CONSTRAINT test_only CHECK (context ->> 'kind' <> '{KIND}') "
                     "NOT VALID")
    try:
        with pytest.raises(psycopg.errors.CheckViolation):
            call(spend, agency, spend[1], fields=OTHER)
        assert len(rows(agency)) == 1 and not spent(g)
    finally:
        with fixture_db() as conn:
            conn.execute("ALTER TABLE public.system_alerts DROP CONSTRAINT test_only")
    assert call(spend, agency, spend[1], fields=OTHER) == "verified"
    assert len(notices(agency)) == 1 and notices(agency)[0]["changed"].split(",") == sorted(OTHER)


def test_only_a_verification_writes_its_alert():
    for role in ("hyperchat_app", "hyperchat_worker"):
        with db(role) as conn, pytest.raises(psycopg.Error):
            conn.execute("SELECT public.system_alert_record(%s, 'admin', %s, '{}')", (KIND, KIND))


def test_without_a_passkey_draft_records_nothing_even_when_the_caller_commits(verifier, agencies):  # noqa: F811
    set_enforcement("draft")
    agency, actor = agencies[0], make_user("payee-draft" + DOMAIN, role="admin")
    with fixture_db() as conn:
        before = conn.execute("SELECT count(*) FROM public.stepup_actor_records").fetchone()[0]
    assert call(None, agency, actor) == "step_up_required" and rows(agency) == []
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.stepup_actor_records").fetchone()[0] == before
    # the refusals that need no passkey still come first
    assert call(None, agency, actor, fields={**FIELDS, "account_last4": "12345"}) == "bad_request"
    assert call(None, agency, actor, action="revoke", fields={}) == "not_verified"
    _, spend = approved(verifier, "payee-draft-ok", ACTION, f"agency:{agency}", approval(FIELDS, "XP"))
    assert call(spend, agency, spend[1]) == "verified"
    assert call(None, agency, actor, action="revoke", fields={}) == "step_up_required"
    assert rows(agency) == [("verified", spend[1])]
    _, spend = approved(verifier, "payee-draft-rev", ACTION, f"agency:{agency}", revocation(agency))
    assert call(spend, agency, spend[1], action="revoke", fields={}) == "revoked"
    assert [a for a, _ in rows(agency)] == ["verified", "revoked"]


def test_enforced_without_a_passkey_is_refused(verifier, agencies):  # noqa: F811
    actor = make_user("payee-active" + DOMAIN, role="admin")
    set_enforcement("active")
    try:
        with pytest.raises(REFUSED, match="step-up required"):
            call(None, agencies[0], actor)
    finally:
        set_enforcement("draft")
    assert rows(agencies[0]) == []


# ── the route ───────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("state", ["draft", "active"])
def test_the_route_asks_for_exactly_what_is_recorded_and_refuses_another_payee(portal, state):  # noqa: F811
    """An approval given for payee A, sent with payee B, is refused."""
    from tests.agency.test_agency_verification_db import session_of
    _, _, agency, _ = partner(portal, f"payee-route-{state}")
    relocate(agency, "XR")
    country("XR", True, ("INR",))
    a, h = admin(portal, f"payee-route-{state}-root")
    uid, sid = session_of(a)
    v, _, auth = approver(uid)
    grant(v, uid, sid, auth, {"action": "session.aal2", "target": "session", "params": {}})  # admin access when active
    set_enforcement(state)
    try:
        _payee_a_then_b(a, h, agency, uid, lambda want: grant(v, uid, sid, auth, want))
    finally:
        set_enforcement("draft")


def _payee_a_then_b(a, h, agency: str, uid: str, approve) -> None:
    url = f"/api/v1/admin/agencies/{agency}/verification"
    body = {"action": "verify", "fields": FIELDS, "evidence": EVIDENCE, "reason": REASON}
    r = a.post(url, headers=h, json=body)
    assert r.status_code == 403 and r.json()["reason"] == "step_up_required", r.text
    want = r.json()["step_up"]
    assert want == {"action": ACTION, "target": f"agency:{agency}", "params": approval(FIELDS, "XR")}
    g = approve(want)
    send = lambda b: a.post(url, headers={**h, GRANT: g["grant_id"]}, json=b)  # noqa: E731
    for changed in ({**body, "fields": {**FIELDS, "account_last4": "9999"}}, {**body, "evidence": {"note": "none"}},
                    {**body, "reason": "x"}):
        r = send(changed)
        assert (r.status_code, r.json()["reason"]) == (403, "step_up_refused"), r.text
    assert rows(agency) == [] and not spent(g)
    r = send(body)
    assert r.status_code == 201 and r.json()["verified"] is True, r.text
    assert send(body).status_code == 403 and rows(agency) == [("verified", uid)]
    end = {"action": "revoke", "evidence": EVIDENCE, "reason": "account closed"}
    r = a.post(url, headers=h, json={**end, "reason": "  "})
    assert (r.status_code, r.json()["code"]) == (400, "reason_required"), r.text
    r = a.post(url, headers=h, json=end)
    assert r.status_code == 403 and r.json()["step_up"]["params"] == revocation(agency, reason="account closed"), r.text
    g = approve(r.json()["step_up"])
    assert send({**end, "reason": "something else"}).status_code == 403 and not spent(g)
    r = send(end)
    assert r.status_code == 201 and r.json()["verified"] is False, r.text


def test_the_route_refuses_what_cannot_be_approved_before_asking(portal):  # noqa: F811
    _, _, agency, _ = partner(portal, "payee-bad")
    relocate(agency, "XS")
    country("XS", True, ("INR",))
    a, h = admin(portal, "payee-bad-root")
    url = f"/api/v1/admin/agencies/{agency}/verification"
    for change in ({"fields": {"legal_name": "A", "account_number": "123456789012"}}, {"evidence": {"n": 1.5}},
                   {"fields": {**FIELDS, "legal_name": "a\nb"}}):
        r = a.post(url, headers=h, json={"action": "verify", "fields": FIELDS, "evidence": EVIDENCE, **change})
        assert (r.status_code, r.json()["code"]) == (400, "bad_request"), r.text
    long = "501001234567"
    for change in ({"fields": {**FIELDS, "beneficiary_ref": long}}, {"reason": long}, {"evidence": {"note": long}},
                   {"action": "revoke", "fields": {}, "reason": long}):
        r = a.post(url, headers=h, json={"action": "verify", "fields": FIELDS, "evidence": EVIDENCE, **change})
        assert (r.status_code, r.json()["code"]) == (400, "bad_request") and long not in r.text, r.text
    with fixture_db() as conn:  # nobody was asked, so nothing was stored for an approval either
        assert conn.execute("SELECT count(*) FROM public.stepup_challenges WHERE canonical LIKE '%%' || %s || '%%'",
                            (long,)).fetchone()[0] == 0
    r = a.post("/api/v1/admin/agencies/00000000-0000-4000-8000-000000000000/verification", headers=h,
               json={"action": "revoke", "evidence": {"note": "x"}, "reason": "x"})
    assert r.status_code == 404
