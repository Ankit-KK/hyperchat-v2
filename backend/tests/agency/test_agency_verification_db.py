"""Partner Program G7 (0104): agency verification with revocation, and creator affiliation activation, fail-closed.

Covered: nothing is verifiable while the agency's country is not enabled (0103); a country's required fields; masked
details only (a stray key such as a full account number refuses the call); the newest event decides, for the agency's
current country; a closed-not-for-cause ('restricted') agency may still be verified; a revocation stops invoice approval
at once, and a revocation and an approval never interleave (0074's lock); activation refuses until the creator is
onboarded with approved KYC and no payout hold and 0082's identity verdict is 'none', opens any missing case first and
keeps it on a refusal (a RESULT, committed), never changes anything on a match, and tells the agency nothing; the lock
order never deadlocks against 0082's case step; agency_affiliation_was_active proves activity from the activation
record, so 0080's 'active_at_checkout' lift passes for a checkout while active and never for one before it; an active
partnership takes a new rate (0081); the ledger poster itself uses the rate at checkout after a rate change and a
termination (owner decision Q-17); the transition guard; grants. Country rows, 0082's policy, fingerprints and case
decisions are written TEST-ONLY, as the owner, with synthetic digests."""

import threading
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from app.auth.tokens import sha256_hex
from app.ledger import poster
from tests.agency.test_agency_commission_accrual_db import accrual, seed_rate
from tests.agency.test_agency_commission_rates_db import _mobile, admin, admin_id, affiliation, ceiling, future
from tests.agency.test_agency_commission_rates_db import post as rate_post
from tests.agency.test_agency_invitations_db import application, invite, redeem
from tests.agency.test_agency_invoicing_db import ADMIN_INV, claim, eligible, partner, store, submit, threshold, \
    upload  # noqa: F401 (store: the fixture)
from tests.agency.test_agency_payout_countries_db import _forget_countries, availability, country, relocate  # noqa: F401
from tests.agency.test_agency_portal_db import AGENCY, owner, portal  # noqa: F401 (portal: the fixture)
from tests.integration import DOMAIN, db, fixture_db, make_donation, make_streamer, make_user, requires_db, \
    update_streamer
from tests.kyc.test_enforcement_db import verify as kyc_session
from tests.kyc.test_kyc_db import configure, unconfigure
from tests.payments.test_ledger_db import POSTER, _paid_in
from tests.stepup.test_sec_a_f_db import GRANT
from tests.stepup.test_stepup_db import approver, grant, present

pytestmark = requires_db
AG = "/api/v1/admin/agencies"
AFF = "/api/v1/admin/agency-affiliations"
FIELDS = {"legal_name": "Northwind Talent LLP", "registered_address": "1 MG Road, Bengaluru",
          "payout_method": "bank_transfer", "account_last4": "4321", "bank_code": "HDFC0001234",
          "tax_id_type": "GSTIN", "tax_id": "29ABCDE1234F1Z5"}
EVIDENCE = {"documents": ["kyb-cert.pdf"], "reviewer_note": "matched registry"}


def session_of(browser) -> tuple[str, str]:
    """(user id, session id) of a signed-in browser."""
    hashes = [sha256_hex(c.value) for c in browser.cookies.jar]
    with fixture_db() as conn:
        return conn.execute("SELECT user_id::text, id::text FROM public.sessions WHERE token_hash = ANY(%s)",
                            (hashes,)).fetchone()


def record(a, h, agency_id: str, action: str = "verify", fields: dict | None = None, reason: str | None = None):
    """As the admin page: the request, then, when the API asks for a passkey (0133: always), once more with a grant for
    exactly what it named, from this browser's own session."""
    send = lambda extra: a.post(f"{AG}/{agency_id}/verification", headers={**h, **extra}, json={  # noqa: E731
        "action": action, "fields": FIELDS if fields is None else fields, "evidence": EVIDENCE, "reason": reason})
    r = send({})
    if r.status_code != 403 or r.json().get("reason") != "step_up_required":
        return r
    uid, sid = session_of(a)
    v, _, auth = approver(uid)
    return send({GRANT: grant(v, uid, sid, auth, r.json()["step_up"])["grant_id"]})


def test_nothing_is_verifiable_while_the_country_is_not_enabled(portal):  # noqa: F811
    _, _, agency_id, _ = partner(portal, "aver-off")
    a, h = admin(portal, "aver-off-root")
    r = record(a, h, agency_id)
    assert (r.status_code, r.json()["code"]) == (409, "country_not_enabled")
    view = a.get(f"{AG}/{agency_id}/verification", headers=h).json()
    assert view == {"verified": False, "events": [],
                    "payouts": {"available": False, "reason": "country_not_enabled", "currencies": []}}


def test_required_fields_masked_details_and_the_newest_event_decides(portal):  # noqa: F811
    _, _, agency_id, _ = partner(portal, "aver-flow")
    relocate(agency_id, "XD")
    country("XD", True, ("INR",), {"tax_id": True, "payout_method": ["bank_transfer"]})
    a, h = admin(portal, "aver-flow-root")
    missing = {k: v for k, v in FIELDS.items() if k != "tax_id"}
    assert record(a, h, agency_id, fields=missing).json()["code"] == "missing_required_field"
    assert record(a, h, agency_id, fields={**FIELDS, "payout_method": "wire"}).json()["code"] == "missing_required_field"
    r = record(a, h, agency_id, fields={**FIELDS, "account_number": "123456789012"})  # never a full account number
    assert (r.status_code, r.json()["code"]) == (400, "bad_request")
    assert record(a, h, agency_id, fields={**FIELDS, "account_last4": "12345"}).json()["code"] == "bad_request"
    assert availability(agency_id) == (False, "unverified", ["INR"])
    r = record(a, h, agency_id)
    assert r.status_code == 201 and r.json()["verified"] is True, r.text
    assert r.json()["events"][0]["account_last4"] == "4321" and "evidence" not in r.json()["events"][0]
    assert availability(agency_id) == (True, "ok", ["INR"])
    assert record(a, h, agency_id, action="revoke").json()["code"] == "reason_required"
    r = record(a, h, agency_id, action="revoke", reason="bank details changed")
    assert r.status_code == 201 and r.json()["verified"] is False and [e["action"] for e in r.json()["events"]] == [
        "revoked", "verified"]
    assert availability(agency_id) == (False, "unverified", ["INR"])
    assert record(a, h, agency_id, action="revoke", reason="again").json()["code"] == "not_verified"
    assert record(a, h, agency_id).json()["verified"] is True  # a new verification
    relocate(agency_id, "XE")  # a verification holds only for the country it was made in
    assert a.get(f"{AG}/{agency_id}/verification", headers=h).json()["verified"] is False
    country("XE", True, ("INR",), {"iban": True})  # a required field the schema does not know
    assert record(a, h, agency_id).json()["code"] == "country_misconfigured"
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency_id,))
    assert record(a, h, agency_id).json()["code"] == "agency_inactive"


def test_a_revocation_stops_approval_at_once(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "aver-approve")
    relocate(agency_id, "XF")
    country("XF", True, ("INR",))
    eligible(agency_id, aff, 10000)
    assert threshold(portal, agency_id, 1000).status_code == 201
    invoice = submit(b, headers, claim(upload(portal, b, headers), 3000, "V-1")).json()["id"]
    with fixture_db() as conn:  # TEST-ONLY: what the document validator records (D2)
        conn.execute("UPDATE public.agency_invoices SET document_state = 'clean' WHERE id = %s", (invoice,))
    a, h = admin(portal, "aver-approve-root")
    decide = lambda action: a.post(f"{ADMIN_INV}/{invoice}/decision", json={"action": action}, headers=h)  # noqa: E731
    assert decide("review").json()["state"] == "under_review"
    assert record(a, h, agency_id).status_code == 201
    assert record(a, h, agency_id, action="revoke", reason="sanctions hit").status_code == 201
    assert decide("approve").json()["error"].startswith("The agency's identity")
    assert record(a, h, agency_id).status_code == 201
    assert decide("approve").json()["state"] == "approved"


def test_a_closed_not_for_cause_agency_may_still_be_verified(portal):  # noqa: F811
    """0080 / OD-P5: a closure not for cause leaves a 'restricted' portal that may still invoice what it earned, so it
    may still be verified; suspended and closed for cause stay refused."""
    _, _, agency_id, _ = partner(portal, "aver-closed")
    relocate(agency_id, "XH")
    country("XH", True, ("INR",))
    a, h = admin(portal, "aver-closed-root")
    assert a.post(f"{AG}/{agency_id}/close", json={"cause": "agency_request", "note": "wound down"},
                  headers=h).status_code == 200
    r = record(a, h, agency_id)
    assert r.status_code == 201 and r.json()["verified"] is True, r.text
    _, _, other, _ = partner(portal, "aver-closed-fc")
    relocate(other, "XH")
    assert a.post(f"{AG}/{other}/close", json={"cause": "for_cause", "note": "breach"}, headers=h).status_code == 200
    assert record(a, h, other).json()["code"] == "agency_inactive"


def _race(start: str, args: tuple, racer, before=lambda conn: None) -> dict:
    """Run `start` (a definer, as hyperchat_app) in an open transaction, start `racer` in a thread, check it waits,
    commit, and return what the racer saw (0080's race pattern). `before`: presents the passkey `start` needs."""
    result, done = {}, threading.Event()

    def run():
        try:
            result["value"] = racer()
        except Exception as exc:  # noqa: BLE001 - the racer's refusal is the result
            result["error"] = type(exc).__name__
        done.set()
    with db() as conn:
        conn.execute("BEGIN")
        before(conn)
        result["first"] = conn.execute(start, args).fetchone()[0]
        worker = threading.Thread(target=run)
        worker.start()
        assert not done.wait(1.5), "the racer did not wait"
        conn.execute("COMMIT")
    worker.join(10)
    assert done.is_set()
    return result


def _under_review(app, local: str, code: str) -> tuple:
    b, headers, agency_id, aff = partner(app, local)
    relocate(agency_id, code)
    country(code, True, ("INR",))
    eligible(agency_id, aff, 10000)
    assert threshold(app, agency_id, 1000).status_code == 201
    invoice = submit(b, headers, claim(upload(app, b, headers), 3000, f"{local}-1")).json()["id"]
    with fixture_db() as conn:  # TEST-ONLY: what the document validator records (D2)
        conn.execute("UPDATE public.agency_invoices SET document_state = 'clean' WHERE id = %s", (invoice,))
    a, h = admin(app, local + "-root")
    assert a.post(f"{ADMIN_INV}/{invoice}/decision", json={"action": "review"}, headers=h).status_code == 200
    assert record(a, h, agency_id).status_code == 201
    return agency_id, invoice, admin_id(local + "-root")


REVOKE = ("SELECT o_result FROM public.agency_verification_record(%s, %s, 'revoke', '{}'::jsonb, "
          "'{\"case\": \"race\"}'::jsonb, 'race test')")
APPROVE = "SELECT o_result FROM public.agency_invoice_decide(%s, %s, 'approve', NULL)"


def _passkey(agency_id: str, actor: str):
    from tests.agency.test_payee_approval_binding_db import revocation
    return lambda conn: present(conn, actor, "agency.verification.record", f"agency:{agency_id}",
                                revocation(agency_id, {"case": "race"}, "race test"))


def test_a_revocation_and_an_approval_never_interleave(portal, store):  # noqa: F811
    """Both take 0074's per-agency lock before reading or writing the verification: an approval waiting on a
    revocation sees it, and a revocation waiting on an approval comes after it."""
    agency_id, invoice, actor = _under_review(portal, "aver-race1", "XI")

    def approve():
        with db() as c:
            return c.execute(APPROVE, (invoice, actor)).fetchone()[0]
    seen = _race(REVOKE, (agency_id, actor), approve, before=_passkey(agency_id, actor))
    assert seen["first"] == "revoked" and seen["value"] == "agency_unverified", seen

    agency_id, invoice, actor = _under_review(portal, "aver-race2", "XJ")

    def revoke():
        with db() as c, c.transaction():
            _passkey(agency_id, actor)(c)
            return c.execute(REVOKE, (agency_id, actor)).fetchone()[0]
    seen = _race(APPROVE, (invoice, actor), revoke)
    assert seen["first"] == "decided" and seen["value"] == "revoked", seen


def test_was_active_is_proven_from_the_activation_record(portal):  # noqa: F811
    aff, _ = affiliation(portal, "aver-was")
    now = datetime.now(UTC)
    with fixture_db() as conn:
        was = lambda at: conn.execute("SELECT public.agency_affiliation_was_active(%s, %s)",  # noqa: E731
                                      (aff, at)).fetchone()[0]
        assert was(now) is False  # never activated
        assert conn.execute("SELECT public.agency_affiliation_was_active(gen_random_uuid(), now())").fetchone()[0] \
            is False
        actor = make_user("aver-was-act" + DOMAIN, role="admin")
        conn.execute("UPDATE public.agency_affiliations SET state = 'active', activated_at = %s, activated_by = %s "
                     "WHERE id = %s", (now - timedelta(days=2), actor, aff))
        conn.execute("UPDATE public.agency_affiliations SET state = 'terminated', terminated_at = %s, "
                     "terminated_by = %s, termination_cause = 'creator_request' WHERE id = %s",
                     (now - timedelta(days=1), actor, aff))
        assert [was(now - timedelta(days=d)) for d in (3, 2, 1.5, 1, 0)] == [False, True, True, False, False]
    with db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):  # owner only, as 0080 granted it
        conn.execute("SELECT public.agency_affiliation_was_active(%s, now())", (aff,))


# ── activation and 0082's identity check ────────────────────────────────────────────────────────────────────────

IDENTITY_TABLES = ("kyc_identity_match_resolutions", "kyc_identity_match_cases", "kyc_identity_fingerprints")
KEY_ID = "test-only"
D, E = "d" * 64, "e" * 64  # synthetic digests (TEST-ONLY: no PAN behind them)


@pytest.fixture
def identity():
    """0082 enabled with a test key and the KYC provider configured; everything reset afterwards."""
    configure()
    with fixture_db() as conn:
        conn.execute("UPDATE public.kyc_identity_matching_policy SET enabled = true, key_id = %s", (KEY_ID,))
    yield
    with fixture_db() as conn, conn.transaction():
        for t in IDENTITY_TABLES:
            conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER {t}_append_only")
            conn.execute(f"DELETE FROM public.{t}")
            conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER {t}_append_only")
        conn.execute("UPDATE public.kyc_identity_matching_policy SET enabled = false, key_id = NULL, "
                     "reviewer_user_id = NULL")
    unconfigure()


def onboarded(app, local: str) -> tuple[str, str, object]:
    """A pending_identity affiliation whose approved creator has an owner with an approved KYC (affiliation() with an
    owner account): (affiliation, the creator owner's user id, the agency owner's signed-in portal browser)."""
    b, headers, _ = owner(app, local)
    _, token = invite(b, headers, local + "-c" + DOMAIN)
    sid = application(local + "-c", mobile=_mobile(local))
    st, aff = redeem(token, sid)
    assert st == "pending_identity"
    uid = make_user(local + "-u" + DOMAIN)
    streamer = make_streamer("authtest-" + local, uid)
    with fixture_db() as conn:
        conn.execute("UPDATE public.user_signups SET review_status = 'approved', reviewed_at = now(), streamer_id = %s, "
                     "email_confirmed_at = coalesce(email_confirmed_at, now()) WHERE id = %s", (streamer, sid))
    kyc_session(uid)
    return aff, uid, b


def creator_owner(local: str) -> str:
    """Another existing creator with an approved KYC (the one an invitee might be)."""
    uid = make_user(local + DOMAIN)
    make_streamer("authtest-" + local, uid)
    kyc_session(uid)
    return uid


def fingerprint(uid: str, digest: str) -> None:
    """TEST-ONLY: a fingerprint as 0082's record function writes it, on a new approved KYC session of `uid`, without
    opening a case (the activation's own call does)."""
    sid = kyc_session(uid)
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.kyc_identity_fingerprints (user_id, kyc_session_id, key_id, digest, created_at) "
                     "SELECT %s, id, %s, %s, clock_timestamp() FROM public.kyc_sessions WHERE session_id = %s",
                     (uid, KEY_ID, digest, sid))


def decisions(uid: str) -> list:
    with fixture_db() as conn:
        return [r[0] for r in conn.execute(
            "SELECT r.decision FROM public.kyc_identity_match_cases k LEFT JOIN public.kyc_identity_match_resolutions r "
            "ON r.case_id = k.id WHERE %s IN (k.user_low, k.user_high) ORDER BY k.opened_at", (uid,))]


def settle(uid: str, decision: str) -> None:
    """TEST-ONLY: the reviewer's decision on uid's open case (0082's resolve needs the reviewer's step-up grant)."""
    with fixture_db() as conn:
        assert conn.execute(
            "INSERT INTO public.kyc_identity_match_resolutions (case_id, decision, reason, reviewer_user_id, grant_id) "
            "SELECT k.id, %s, 'decided in the test', gen_random_uuid(), gen_random_uuid() "
            "FROM public.kyc_identity_match_cases k WHERE %s IN (k.user_low, k.user_high) AND NOT EXISTS "
            "(SELECT 1 FROM public.kyc_identity_match_resolutions r WHERE r.case_id = k.id)",
            (decision, uid)).rowcount == 1


def state(aff: str) -> tuple:
    with fixture_db() as conn:
        return conn.execute("SELECT f.state, f.activated_at IS NOT NULL, (SELECT count(*) FROM "
                            "public.agency_affiliation_events e WHERE e.affiliation_id = f.id) FROM "
                            "public.agency_affiliations f WHERE f.id = %s", (aff,)).fetchone()


def test_activation_refuses_until_every_check_passes(portal, identity):  # noqa: F811
    aff, streamer = affiliation(portal, "aver-act")
    a, h = admin(portal, "aver-act-root")
    activate = lambda f: a.post(f"{AFF}/{f}/activate", headers=h)  # noqa: E731
    code = lambda f: activate(f).json()["code"]  # noqa: E731
    assert code(aff) == "creator_not_onboarded"  # the creator has no owner account yet
    uid = make_user("aver-act-u" + DOMAIN)
    update_streamer(streamer, user_id=uid)
    assert code(aff) == "kyc_not_approved"
    kyc_session(uid)
    with fixture_db() as conn:
        hold = conn.execute("INSERT INTO public.kyc_payout_holds (user_id, reason) VALUES (%s, 'non_pan_kyc') "
                            "RETURNING id", (uid,)).fetchone()[0]
    assert code(aff) == "kyc_payout_hold"
    with fixture_db() as conn:
        conn.execute("UPDATE public.kyc_payout_holds SET cleared_at = now(), cleared_reason = 'pan_verified' "
                     "WHERE id = %s", (hold,))
    before = state(aff)
    r = activate(aff)  # no fingerprint of this creator: 0082 says 'unavailable', fail closed
    assert (r.status_code, r.json()["code"]) == (409, "identity_check_unavailable") and state(aff) == before
    fingerprint(uid, D)
    r = activate(aff)
    assert r.status_code == 200 and r.json()["affiliation"]["state"] == "active", r.text
    assert r.json()["affiliation"]["activated_at"] and r.json()["affiliation"]["activated_by"]
    assert code(aff) == "invalid_state"
    with fixture_db() as conn:  # the guard: only termination follows, the activation never changes
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE public.agency_affiliations SET state = 'pending_identity' WHERE id = %s", (aff,))
    with fixture_db() as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE public.agency_affiliations SET activated_at = now() - interval '1 day' "
                         "WHERE id = %s", (aff,))
    with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):  # never inserted active
        conn.execute("INSERT INTO public.agency_affiliations (state, activated_at) VALUES ('active', now())")
    assert "active" in a.get(f"{AFF}?state=active", headers=h).text


def test_a_shared_pan_opens_a_case_that_survives_the_refusal_and_each_new_pan_gets_its_own(portal, identity):  # noqa: F811
    aff, uid, _ = onboarded(portal, "aver-pan")
    other = creator_owner("aver-pan-other")
    fingerprint(other, D)
    fingerprint(uid, D)  # recorded without a case (as for a creator page added later): the activation opens it
    a, h = admin(portal, "aver-pan-root")
    before = state(aff)
    r = a.post(f"{AFF}/{aff}/activate", headers=h)
    assert (r.status_code, r.json()["code"]) == (409, "identity_ambiguous")
    assert decisions(uid) == [None] and state(aff) == before  # the case was committed; nothing else was written
    assert a.post(f"{AFF}/{aff}/activate", headers=h).json()["code"] == "identity_ambiguous"
    assert decisions(uid) == [None]  # idempotent: still one case
    fingerprint(other, E)  # a second shared PAN arrives while the first case is open: no case yet
    fingerprint(uid, E)
    assert decisions(uid) == [None]
    settle(uid, "different_people")
    r = a.post(f"{AFF}/{aff}/activate", headers=h)  # F2 opens the second PAN's case after the first is settled
    assert r.json()["code"] == "identity_ambiguous" and decisions(uid) == ["different_people", None]
    settle(uid, "different_people")
    r = a.post(f"{AFF}/{aff}/activate", headers=h)
    assert r.status_code == 200 and r.json()["affiliation"]["state"] == "active", r.text


def test_a_match_is_held_for_review_and_the_agency_learns_nothing(portal, identity):  # noqa: F811
    aff, uid, b = onboarded(portal, "aver-match")
    other = creator_owner("aver-match-other")
    fingerprint(other, D)
    fingerprint(uid, D)
    a, h = admin(portal, "aver-match-root")
    assert a.post(f"{AFF}/{aff}/activate", headers=h).json()["code"] == "identity_ambiguous"
    settle(uid, "same_person")
    before = state(aff)
    r = a.post(f"{AFF}/{aff}/activate", headers=h)
    assert (r.status_code, r.json()["code"]) == (409, "identity_match")
    assert state(aff) == before == ("pending_identity", False, before[2])  # owner 12-08: nothing changes by itself
    seen = b.get("/api/v1/agency/dashboard", headers=AGENCY).text.lower()
    assert all(word not in seen for word in ("identity", "match", "ambiguous", "case", "kyc"))


def test_the_lock_order_never_deadlocks(portal, identity):  # noqa: F811
    """The order (agencies row, 0074's lock, the affiliation, 0082's lock): a fingerprint recording (0082's lock only)
    and an invoice decision (0074's lock only) each wait for an activation at most, and it for neither in a cycle."""
    aff, uid, _ = onboarded(portal, "aver-dl")
    fingerprint(uid, D)
    other = creator_owner("aver-dl-other")
    fingerprint(other, E)  # covered and distinct: the verdict is 'none'
    actor = admin_id_of(portal, "aver-dl-root")

    def open_cases():  # 0082's case step (its record function calls it): the identity lock only
        with fixture_db() as c:
            return c.execute("SELECT public.kyc_identity_match_cases_open(%s)", (other,)).fetchone()[0]
    seen = _race("SELECT o_result FROM public.agency_affiliation_activate(%s, %s)", (aff, actor), open_cases)
    assert seen["first"] == "activated" and seen.get("value") == 0 and "error" not in seen, seen


def test_an_activation_is_dated_after_its_locks(portal, identity):  # noqa: F811
    """activated_at is clock_timestamp() after every lock: an activation that waited on 0082's identity lock is dated
    after the wait, so a donation checked out during the wait never counts as 'active at checkout'."""
    aff, uid, _ = onboarded(portal, "aver-when")
    fingerprint(uid, D)
    actor = admin_id_of(portal, "aver-when-root")
    result, done = {}, threading.Event()

    def run():
        with db() as c:
            result["value"] = c.execute("SELECT o_result FROM public.agency_affiliation_activate(%s, %s)",
                                        (aff, actor)).fetchone()[0]
        done.set()
    with fixture_db() as hold:
        hold.execute("BEGIN")
        hold.execute("SELECT pg_advisory_xact_lock(1768189283, 0)")  # 0082's identity lock
        worker = threading.Thread(target=run)
        worker.start()
        assert not done.wait(1.5), "the activation did not wait for the identity lock"
        released = hold.execute("SELECT clock_timestamp()").fetchone()[0]
        hold.execute("COMMIT")
    worker.join(10)
    assert result.get("value") == "activated", result
    with fixture_db() as conn:
        activated_at = conn.execute("SELECT activated_at FROM public.agency_affiliations WHERE id = %s",
                                    (aff,)).fetchone()[0]
    assert activated_at >= released, (activated_at, released)


def test_an_activation_whose_administrator_expires_during_the_identity_check_is_refused(portal, identity):  # noqa: F811
    """0137: the first check has passed and holds the session, so only the clock can end it. The second one, after the
    identity check, is an error, so the route undoes the whole transaction (the answer:
    test_administrator_session_answers_units.py)."""
    aff, uid, _ = onboarded(portal, "aver-late")
    other = creator_owner("aver-late-other")
    fingerprint(other, D)
    fingerprint(uid, D)
    actor = admin_id_of(portal, "aver-late-root")
    with db() as c:  # the first PAN's case is settled, so the verdict is 'none' and nothing else stops it
        assert c.execute("SELECT o_result FROM public.agency_affiliation_activate(%s, %s)",
                         (aff, actor)).fetchone()[0] == "identity_ambiguous"
    settle(uid, "different_people")
    before, out = state(aff), {}

    def run():
        with db() as c:
            try:
                out["answer"] = c.execute("SELECT o_result FROM public.agency_affiliation_activate(%s, %s)",
                                          (aff, actor)).fetchone()[0]
            except psycopg.Error as exc:
                out["error"] = exc
    with fixture_db() as hold:
        hold.execute("BEGIN")
        hold.execute("SELECT pg_advisory_xact_lock(1768189283, 0)")  # 0082's identity lock
        with fixture_db() as conn:
            conn.execute("UPDATE public.sessions SET idle_expires_at = clock_timestamp() + interval '2 seconds' "
                         "WHERE user_id = %s", (actor,))
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        hold.execute("SELECT pg_sleep(3)")  # past the expiry
        assert out == {}, "the activation did not wait for the identity lock"
        hold.execute("COMMIT")
    worker.join(10)
    assert isinstance(out.get("error"), psycopg.errors.InsufficientPrivilege) and "no longer signed in" in str(out["error"])
    assert state(aff) == before and decisions(uid) == ["different_people"]


def admin_id_of(app, local: str) -> str:
    admin(app, local)
    return admin_id(local)


def test_a_lift_proves_the_partnership_was_active_at_checkout(portal, identity):  # noqa: F811
    """0080's 'active_at_checkout' basis, now that G7 proves activity: a donation checked out while the partnership was
    active but posted after its termination is lifted; one checked out before the activation never is."""
    aff, uid, _ = onboarded(portal, "aver-lift")
    fingerprint(uid, D)
    a, h = admin(portal, "aver-lift-root")
    assert a.post(f"{AFF}/{aff}/activate", headers=h).status_code == 200
    with fixture_db() as conn:
        agency_id, streamer = conn.execute("SELECT f.agency_id::text, u.streamer_id::text FROM "
                                           "public.agency_affiliations f JOIN public.user_signups u ON u.id = f.signup_id "
                                           "WHERE f.id = %s", (aff,)).fetchone()
    during = make_donation(streamer, moderation="approved", at=datetime.now(UTC))
    before = make_donation(streamer, moderation="approved", at=datetime.now(UTC) - timedelta(days=1))
    assert a.post(f"{AFF}/{aff}/terminate", json={"cause": "creator_request", "note": "ended"},
                  headers=h).status_code == 200
    for did, minor in ((during, 3000), (before, 2000)):  # TEST-ONLY: posted after the termination, as 0073 holds them
        with fixture_db() as conn:
            conn.execute("INSERT INTO public.agency_commission_accruals (donation_id, affiliation_id, agency_id, "
                         "streamer_id, currency, rate_bp, fee_bp, applied_bp, amount_minor, amount_inr_paise, state, "
                         "hold_reason, ledger_entry_id) VALUES (%s, %s, %s, %s, 'INR', 300, 1100, 300, %s, %s, 'on_hold', "
                         "'affiliation_not_active', (SELECT COALESCE(max(ledger_entry_id), 0) + 900000000 FROM "
                         "public.agency_commission_accruals))", (did, aff, agency_id, streamer, minor, minor))
    lift = ("SELECT public.agency_commission_hold_lift(%s, 'active_at_checkout', NULL, NULL, %s::uuid[], 1, %s, "
            "'checked out while active (test)')")
    with fixture_db() as conn, pytest.raises(Exception, match="not proven active at checkout"):
        conn.execute(lift, (agency_id, [before], 2000))
    with fixture_db() as conn:
        assert conn.execute(lift, (agency_id, [during], 3000)).fetchone()[0]
        assert conn.execute("SELECT public.agency_commission_block_reason(%s)", (during,)).fetchone()[0] is None
        assert conn.execute("SELECT public.agency_commission_block_reason(%s)", (before,)).fetchone()[0] == \
            "affiliation_not_active"


@pytest.mark.usefixtures("accounting_active")
@pytest.mark.parametrize("cause", [None, "creator_request", "for_cause"])
def test_commission_posted_late_keeps_the_rate_at_checkout(portal, cause):  # noqa: F811
    """Owner decision Q-17, through the ledger poster's own pass (no accrual is written by hand): a donation checked out
    at 5 % and posted after the rate became 9 % earns 5 %. Posted after a termination it is held, at the same rate,
    until the owner's lift; a for-cause termination refuses that lift; a checkout after the termination earns nothing."""
    local = "aver-q17-" + {None: "open", "creator_request": "ended", "for_cause": "cause"}[cause]
    aff, streamer = affiliation(portal, local)
    a, h = admin(portal, local + "-root")
    now = datetime.now(UTC)
    with fixture_db() as conn:  # TEST-ONLY: activated three days ago, as agency_affiliation_activate records it
        agency_id = conn.execute("UPDATE public.agency_affiliations SET state = 'active', activated_at = %s, "
                                 "activated_by = %s WHERE id = %s RETURNING agency_id::text",
                                 (now - timedelta(days=3), admin_id(local + "-root"), aff)).fetchone()[0]
    seed_rate(aff, 500, now - timedelta(days=5))
    did, _ = _paid_in(streamer, "200.00", "200.00", "INR", at=now - timedelta(days=2))
    with fixture_db() as conn:  # TEST-ONLY: the rate change, after the checkout and before the posting
        conn.execute("INSERT INTO public.agency_commission_rates (affiliation_id, agency_id, rate_bp, effective_from, "
                     "set_by, reason, created_at) VALUES (%s, %s, 900, %s, %s, 'test fixture', %s)",
                     (aff, agency_id, now - timedelta(days=1), admin_id(local + "-root"), now - timedelta(days=1.1)))
    newer, _ = _paid_in(streamer, "200.00", "200.00", "INR", at=now - timedelta(hours=1))
    if cause:
        assert a.post(f"{AFF}/{aff}/terminate", json={"cause": cause, "note": "ended"}, headers=h).status_code == 200
    late, _ = _paid_in(streamer, "200.00", "200.00", "INR", at=datetime.now(UTC) + timedelta(hours=1))
    with db(POSTER) as conn:
        poster.run_pass(conn, batch=1000, max_batches=100)  # recognizes the donations, then accrues the commission

    held = ("on_hold", "affiliation_not_active") if cause else ("accrued", None)
    assert accrual(did)[:7] == (500, 1100, 500, 1000, 1000, *held)  # 5 % of 200.00, not 9 %
    assert accrual(newer)[:7] == (900, 1100, 900, 1800, 1800, *held)
    if cause is None:
        assert accrual(late)[0] == 900
        return
    assert accrual(late) is None
    blocked = lambda c: c.execute("SELECT public.agency_commission_block_reason(%s)", (did,)).fetchone()[0]  # noqa: E731
    lift = ("SELECT public.agency_commission_hold_lift(%s, 'active_at_checkout', NULL, NULL, %s::uuid[], 2, 2800, "
            "'checked out while active (test)')", (agency_id, [did, newer]))
    with fixture_db() as conn:  # for cause: held for the owner's decision on the case
        assert blocked(conn) == ("for_cause_hold" if cause == "for_cause" else "affiliation_not_active")
    if cause == "for_cause":
        with fixture_db() as conn, pytest.raises(psycopg.errors.CheckViolation, match="for-cause hold"):
            conn.execute(*lift)
        return
    with fixture_db() as conn:
        conn.execute(*lift)
        assert blocked(conn) is None  # payable again, as far as 0080 is concerned
    with db(POSTER) as conn:
        assert poster.run_pass(conn, batch=1000, max_batches=100)["agency_commission"]["posted"] == 0
    assert accrual(did)[3] == 1000  # posted once; the lift changes no amount


def test_an_activated_partnership_can_get_a_new_prospective_rate(portal, identity):  # noqa: F811
    """0081 accepts 'active' in agency_commission_rate_set, so activation never freezes the rate."""
    aff, uid, _ = onboarded(portal, "aver-rate")
    fingerprint(uid, D)
    a, h = admin(portal, "aver-rate-root")
    assert a.post(f"{AFF}/{aff}/activate", headers=h).status_code == 200
    ceiling(1100)  # the migration's ceiling; the helper adds TEST-ONLY zero costs
    r = rate_post(a, h, aff, rate=300, when=future(3))
    assert r.status_code == 201, r.text


def test_runtime_roles_cannot_write_or_read_the_evidence(portal):  # noqa: F811
    _, _, agency_id, aff = partner(portal, "aver-grants")
    with db() as conn:
        assert conn.execute("SELECT count(account_last4) FROM public.agency_payee_verifications").fetchone()
        for sql, args in (("SELECT evidence FROM public.agency_payee_verifications", ()),
                          ("SELECT public.agency_verified(%s)", (agency_id,)),
                          ("SELECT public.agency_identity_verdict(gen_random_uuid())", ()),
                          ("SELECT public.kyc_identity_match_cases_open(gen_random_uuid())", ()),
                          ("UPDATE public.agency_affiliations SET state = 'active' WHERE id = %s", (aff,))):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql, args)
    with db("hyperchat_worker") as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("SELECT * FROM public.agency_affiliation_activate(%s, gen_random_uuid())", (aff,))
