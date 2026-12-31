"""Partner Program (migration 0080): suspension and reinstatement (OD-P4), the OD-P5 restricted portal and for-cause
holds (agency-wide or one partnership; admin, owner), the owner's decisions and hold lifts, the block reason the funds
work reads, and the races between a closure and a sign-in, a reset redemption or an invoice submission, and between
reinstatement and an open hold. Real app, scratch database, synthetic rows; accruals, eligibility markers and ledger
reversals are TEST-ONLY fixtures written as the owner (as in test_agency_invoicing_db)."""

import itertools
import threading
import uuid

import psycopg
import pytest

from app.auth.passwords import hash_password
from tests.agency.test_agency_commission_rates_db import _mobile, admin
from tests.agency.test_agency_invitations_db import application, invite, redeem
from tests.agency.test_agency_invoicing_db import (
    ADMIN_INV,
    INV,
    balance,
    claim,
    eligible,
    partner,
    store,  # noqa: F401 - fixture
    submit,
    threshold,
    upload,
)
from tests.agency.test_agency_portal_db import AGENCY, portal  # noqa: F401 - fixture
from tests.integration import DOMAIN, PASSWORD, db, fixture_db, make_user, new_browser, requires_db
from tests.payments.test_accounting_db import _creator, _paid

pytestmark = requires_db
AG = "/api/v1/admin/agencies"
AFF = "/api/v1/admin/agency-affiliations"
REFUSED = psycopg.errors.InsufficientPrivilege
LOGIN, FORGOT, RESET = ("/api/v1/agency/auth/login", "/api/v1/agency/auth/password/forgot",
                        "/api/v1/agency/auth/password/reset")
_SEQ = itertools.count()


@pytest.fixture(autouse=True)
def _fresh_limits():
    with fixture_db() as conn:
        conn.execute("DELETE FROM public.rate_limits WHERE endpoint LIKE 'agency-auth:%'")
    yield


def _status(app, agency_id: str, action: str, local: str, **body):
    a, h = admin(app, f"{local}-adm{next(_SEQ)}")  # a fresh admin per call (an email is unique)
    return a.post(f"{AG}/{agency_id}/{action}", json=body, headers=h)


def _admin_id(app, local: str) -> str:
    admin(app, local)
    with fixture_db() as conn:
        return conn.execute("SELECT id::text FROM public.users WHERE email = %s", (local + DOMAIN,)).fetchone()[0]


def _login(app, email: str):
    b = new_browser(app)
    return b, b.post(LOGIN, json={"email": email, "password": PASSWORD}, headers=AGENCY)


def _open_hold(agency_id: str, affiliation: str | None = None) -> str | None:
    with fixture_db() as conn:
        row = conn.execute("SELECT h.id::text FROM public.agency_for_cause_holds h WHERE h.agency_id = %s "
                           "AND h.affiliation_id IS NOT DISTINCT FROM %s::uuid AND NOT EXISTS "
                           "(SELECT 1 FROM public.agency_for_cause_decisions d WHERE d.hold_id = h.id)",
                           (agency_id, affiliation)).fetchone()
    return row[0] if row else None


def _decide(hold: str, decision: str) -> str:
    with fixture_db() as conn:  # the owner: the only writer (no runtime role can)
        return conn.execute("INSERT INTO public.agency_for_cause_decisions (hold_id, decision, note) VALUES "
                            "(%s, %s, 'owner decision (test)') RETURNING id::text", (hold, decision)).fetchone()[0]


def _event(agency_id: str, action: str) -> str:
    with fixture_db() as conn:
        return conn.execute("SELECT id::text FROM public.agency_status_events WHERE agency_id = %s AND action = %s "
                            "ORDER BY created_at DESC LIMIT 1", (agency_id, action)).fetchone()[0]


def _lift(agency_id: str, basis: str, donations: list[str], count: int, net: int, event: str | None = None,
          decision: str | None = None):
    with fixture_db() as conn:
        return conn.execute("SELECT public.agency_commission_hold_lift(%s, %s, %s, %s, %s::uuid[], %s, %s, "
                            "'lift (test)')", (agency_id, basis, event, decision, donations, count, net)).fetchone()[0]


def _held(agency_id: str, aff: str, minor: int, reason: str) -> str:
    """TEST-ONLY: an accrual posted on hold for `reason`, marked eligible (as the future F3 writer would)."""
    did, _ = _paid(_creator())
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.agency_commission_accruals (donation_id, affiliation_id, agency_id, streamer_id, "
                     "currency, rate_bp, fee_bp, applied_bp, amount_minor, amount_inr_paise, state, hold_reason, "
                     "ledger_entry_id) VALUES (%s, %s, %s, gen_random_uuid(), 'INR', 300, 1100, 300, %s, %s, 'on_hold', "
                     "%s, (SELECT COALESCE(max(ledger_entry_id), 0) + 900000000 FROM public.agency_commission_accruals))",
                     (did, aff, agency_id, minor, minor, reason))
        conn.execute("INSERT INTO public.agency_commission_eligibility (donation_id, evidence, recorded_by) "
                     "VALUES (%s, '{\"fixture\": true}', 'test')", (did,))
    return did


def _reason(did: str) -> str | None:
    with fixture_db() as conn:
        return conn.execute("SELECT public.agency_commission_block_reason(%s)", (did,)).fetchone()[0]


def _second_affiliation(b, headers, local: str) -> str:
    _, token = invite(b, headers, local + "-c2" + DOMAIN)
    return redeem(token, application(local + "-c2", mobile=_mobile(local + "2")))[1]


# ── suspension and reinstatement ─────────────────────────────────────────────────────────────────────────────────

def test_a_suspended_agency_keeps_its_portal_but_cannot_invite_or_invoice_until_reinstated(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "ash-susp")
    assert _status(portal, agency_id, "suspend", "ash-susp", cause="admin_decision", note=" ").status_code == 400
    r = _status(portal, agency_id, "suspend", "ash-susp", cause="admin_decision", note="contract review")
    assert r.status_code == 200 and r.json()["agency"]["status"] == "suspended"
    assert r.json()["agency"]["for_cause_hold_open"] is False
    assert b.get("/api/v1/agency/dashboard", headers=AGENCY).status_code == 200  # OD-P4: the portal stays
    assert b.post("/api/v1/agency/invitations", json={"email": "ash-susp-new" + DOMAIN},
                  headers=headers).status_code != 201  # 0064: no new creator invitation while suspended
    up = b.post(f"{INV}/documents", json={"size": 100}, headers=headers)
    assert (up.status_code, up.json()["error"]) == (409, "A suspended or closed agency cannot submit invoices")
    again = _status(portal, agency_id, "suspend", "ash-susp", cause="admin_decision", note="twice")
    assert (again.status_code, again.json()["error"]) == (409, "Only an active agency can be suspended")
    r = _status(portal, agency_id, "reinstate", "ash-susp", note="review done")
    assert r.status_code == 200 and r.json()["agency"]["status"] == "active"
    assert _status(portal, agency_id, "reinstate", "ash-susp", note="twice").status_code == 409
    with fixture_db() as conn:
        assert [r[0] for r in conn.execute("SELECT action FROM public.agency_status_events WHERE agency_id = %s "
                                           "ORDER BY created_at", (agency_id,))] == ["suspended", "reinstated"]
    assert b.post(f"{INV}/documents", json={"size": 100}, headers=headers).status_code == 201


def test_a_for_cause_suspension_holds_until_the_owner_decides_and_only_the_owner_can(portal):  # noqa: F811
    b, _, agency_id, _ = partner(portal, "ash-fc")
    r = _status(portal, agency_id, "suspend", "ash-fc", cause="for_cause", note="suspected fraud")
    assert r.json()["agency"]["for_cause_hold_open"] is True
    assert b.get("/api/v1/agency/me", headers=AGENCY).status_code == 200  # a for-cause suspension does not lock out
    hold = _open_hold(agency_id)
    refused = _status(portal, agency_id, "reinstate", "ash-fc", note="too early")
    assert (refused.status_code, refused.json()["error"]) == (
        409, "A for-cause hold is open: only the owner's recorded decision can lift it")
    for role in ("hyperchat_app", "hyperchat_auth", "hyperchat_worker"):  # no runtime role writes a hold or decision
        with db(role) as conn, pytest.raises(REFUSED):
            conn.execute("INSERT INTO public.agency_for_cause_decisions (hold_id, decision, note) VALUES "
                         "(%s, 'released', 'x')", (hold,))
        with db(role) as conn, pytest.raises(REFUSED):
            conn.execute("INSERT INTO public.agency_for_cause_holds (agency_id, opened_by, note) VALUES "
                         "(%s, 'owner', 'x')", (agency_id,))
    with fixture_db() as conn:
        row = conn.execute("INSERT INTO public.agency_for_cause_decisions (hold_id, decision, note, recorded_by, "
                           "created_at) VALUES (%s, 'withheld', '  withheld after audit ', 'someone-else', "
                           "'2020-01-01') RETURNING recorded_by, created_at > now() - interval '1 minute', note",
                           (hold,)).fetchone()
        assert row[1] is True and row[2] == "withheld after audit" and row[0] != "someone-else"  # audit fields ours
        with pytest.raises(Exception, match="append-only|cannot be"):  # final, for the owner too
            conn.execute("UPDATE public.agency_for_cause_decisions SET decision = 'released' WHERE hold_id = %s", (hold,))
    assert _open_hold(agency_id) is None
    assert _status(portal, agency_id, "reinstate", "ash-fc", note="decided").status_code == 200  # 'withheld' too


# ── the shared access rule: restricted portal, for-cause lockout, owner holds ───────────────────────────────────

def test_a_closure_not_for_cause_leaves_a_restricted_portal_and_for_cause_locks_it(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "ash-rp")
    assert _status(portal, agency_id, "close", "ash-rp", cause="agency_request", note="ended").status_code == 200
    rb, r = _login(portal, "ash-rp" + DOMAIN)
    assert r.status_code == 200
    h = {**AGENCY, "x-csrf-token": r.json()["csrf_token"]}
    assert rb.get("/api/v1/agency/me", headers=AGENCY).json()["agency"]["portal_access"] == "restricted"
    assert rb.get(INV, headers=AGENCY).status_code == 200
    assert rb.post(f"{INV}/documents", json={"size": 100}, headers=h).status_code == 201  # invoice submission stays
    for path in ("/api/v1/agency/dashboard", "/api/v1/agency/invitations"):  # not on the allow-list: closed
        resp = rb.get(path, headers=AGENCY)
        assert (resp.status_code, resp.json()["error"]) == (
            403, "This closed agency can only view its balance and submit invoices"), path
    _, _, other, _ = partner(portal, "ash-fcc")
    assert _status(portal, other, "close", "ash-fcc", cause="for_cause", note="breach").status_code == 200
    assert _login(portal, "ash-fcc" + DOMAIN)[1].status_code == 401
    sent = len(portal.app_state.auth.sender.sent)
    assert portal.post(FORGOT, json={"email": "ash-fcc" + DOMAIN}, headers=AGENCY).status_code == 202
    assert len(portal.app_state.auth.sender.sent) == sent
    hold = _open_hold(other)
    with fixture_db() as conn:
        assert conn.execute("SELECT public.agency_portal_access(%s), public.agency_funds_hold(%s)",
                            (other, other)).fetchone() == ("none", "for_cause_hold")
        assert conn.execute("SELECT public.agency_portal_access(%s), public.agency_funds_hold(%s)",
                            (agency_id, agency_id)).fetchone() == ("restricted", None)
    _decide(hold, "released")  # Q2.5: a for-cause closure stays locked out whatever the owner decides
    assert _login(portal, "ash-fcc" + DOMAIN)[1].status_code == 401


def test_an_owner_hold_on_a_closed_agency_ends_its_restricted_portal_and_its_sessions(portal):  # noqa: F811
    _, _, agency_id, _ = partner(portal, "ash-own")
    assert _status(portal, agency_id, "close", "ash-own", cause="admin_decision", note="ended").status_code == 200
    rb, r = _login(portal, "ash-own" + DOMAIN)
    assert r.status_code == 200 and rb.get("/api/v1/agency/me", headers=AGENCY).status_code == 200
    with fixture_db() as conn:
        with pytest.raises(psycopg.errors.CheckViolation):  # the owner's hold needs a note
            conn.execute("INSERT INTO public.agency_for_cause_holds (agency_id, opened_by) VALUES (%s, 'owner')",
                         (agency_id,))
        conn.execute("INSERT INTO public.agency_for_cause_holds (agency_id, opened_by, note) VALUES "
                     "(%s, 'owner', 'fraud found after the closure')", (agency_id,))
        assert conn.execute("SELECT public.agency_portal_access(%s)", (agency_id,)).fetchone()[0] == "none"
    assert rb.get("/api/v1/agency/me", headers=AGENCY).status_code == 401  # its live session is gone
    assert _login(portal, "ash-own" + DOMAIN)[1].status_code == 401
    _decide(_open_hold(agency_id), "released")  # released: restricted access is back, through a new sign-in only
    assert rb.get("/api/v1/agency/me", headers=AGENCY).status_code == 401
    assert _login(portal, "ash-own" + DOMAIN)[1].status_code == 200


def test_a_restricted_agency_resets_its_password_and_a_for_cause_closure_kills_an_issued_link(portal):  # noqa: F811
    _, _, agency_id, _ = partner(portal, "ash-rs")
    assert _status(portal, agency_id, "close", "ash-rs", cause="admin_decision", note="ended").status_code == 200
    portal.post(FORGOT, json={"email": "ash-rs" + DOMAIN}, headers=AGENCY)
    token = portal.app_state.auth.sender.sent[-1].text.splitlines()[3].split("token=", 1)[1]
    assert portal.post(RESET, json={"token": token, "new_password": "Restricted-Pass-80"},
                       headers=AGENCY).status_code == 200
    _, _, other, _ = partner(portal, "ash-rs2")
    portal.post(FORGOT, json={"email": "ash-rs2" + DOMAIN}, headers=AGENCY)
    token = portal.app_state.auth.sender.sent[-1].text.splitlines()[3].split("token=", 1)[1]
    assert _status(portal, other, "close", "ash-rs2", cause="for_cause", note="breach").status_code == 200
    assert portal.post(RESET, json={"token": token, "new_password": "Too-Late-Pass-80"},
                       headers=AGENCY).status_code == 400


# ── what blocks an accrual, lifts, withholding, the balance ────────────────────────────────────────────────────

def test_a_for_cause_termination_holds_only_that_partnerships_amounts(portal):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "ash-term")
    other_aff = _second_affiliation(b, headers, "ash-term")
    held_here, payable_there = eligible(agency_id, aff, 1000), eligible(agency_id, other_aff, 2000)
    a, h = admin(portal, "ash-term-root")
    assert a.post(f"{AFF}/{aff}/terminate", json={"cause": "for_cause", "note": "breach"}, headers=h).status_code == 200
    assert _open_hold(agency_id, aff) is not None and _open_hold(agency_id) is None
    assert (_reason(held_here), _reason(payable_there)) == ("for_cause_hold", None)
    assert balance(b)["eligible_minor"] == 2000
    assert _reason(str(uuid.uuid4())) == "unknown_accrual"  # never NULL for something that is not an accrual


def test_every_lift_is_refused_until_g7_proves_an_affiliation_was_active(portal):  # noqa: F811
    """Q3.1: hold_reason can hide 'affiliation_not_active' (0073 checks the agency first), and no affiliation can be
    active before G7, so a lift must prove activation and is refused today. Also: explicit accruals, count and net."""
    b, headers, agency_id, aff = partner(portal, "ash-lift")
    pre_activation = _held(agency_id, aff, 2000, "affiliation_not_active")
    assert _status(portal, agency_id, "suspend", "ash-lift", cause="admin_decision", note="pause").status_code == 200
    during = _held(agency_id, aff, 4000, "agency_suspended")
    with pytest.raises(Exception, match="basis"):  # not reinstated yet
        _lift(agency_id, "reinstatement", [during], 1, 4000, event=_event(agency_id, "suspended"))
    assert _status(portal, agency_id, "reinstate", "ash-lift", note="resumed").status_code == 200
    reinstated = _event(agency_id, "reinstated")
    with pytest.raises(Exception, match="expected 1 accrual"):  # the owner's figures must match what is named
        _lift(agency_id, "reinstatement", [during], 1, 3999, event=reinstated)
    with pytest.raises(Exception, match="expected 2 accrual"):  # a donation that is not this agency's accrual
        _lift(agency_id, "reinstatement", [during, str(uuid.uuid4())], 2, 4000, event=reinstated)
    with pytest.raises(Exception, match="never lifts"):  # only active_at_checkout lifts affiliation_not_active
        _lift(agency_id, "reinstatement", [pre_activation], 1, 2000, event=reinstated)
    with pytest.raises(Exception, match="not proven active at checkout"):  # G7 seam: refused today
        _lift(agency_id, "reinstatement", [during], 1, 4000, event=reinstated)
    for role in ("hyperchat_app", "hyperchat_worker"):
        with db(role) as conn, pytest.raises(REFUSED):
            conn.execute("SELECT public.agency_commission_hold_lift(%s, 'reinstatement', %s, NULL, %s::uuid[], 1, 4000, "
                         "'x')", (agency_id, reinstated, [during]))
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.agency_commission_hold_lifts WHERE agency_id = %s",
                            (agency_id,)).fetchone()[0] == 0
        held = {r[0]: r[1] for r in conn.execute("SELECT donation_id::text, reason FROM "
                                                 "public.agency_commission_held(%s)", (agency_id,))}
    assert held == {pre_activation: "affiliation_not_active", during: "agency_suspended"}
    assert balance(b).get("eligible_minor", 0) == 0


def test_withheld_blocks_even_accrued_commission_and_a_later_release_supersedes_it(portal):  # noqa: F811
    b, _, agency_id, aff = partner(portal, "ash-wh")
    before = eligible(agency_id, aff, 1000)  # 'accrued' before anything happened
    assert _status(portal, agency_id, "suspend", "ash-wh", cause="for_cause", note="audit").status_code == 200
    held = _held(agency_id, aff, 3000, "agency_suspended")
    assert (_reason(before), _reason(held)) == ("for_cause_hold", "for_cause_hold")
    hold = _open_hold(agency_id)
    _decide(hold, "withheld")
    assert (_reason(before), _reason(held)) == ("withheld", "withheld")  # recorded, never deleted, never counted
    assert balance(b).get("eligible_minor", 0) == 0
    assert _status(portal, agency_id, "reinstate", "ash-wh", note="decided").status_code == 200
    after = eligible(agency_id, aff, 500)  # new commission after the decision is normal
    assert _reason(after) is None and balance(b)["eligible_minor"] == 500
    _decide(hold, "released")  # the owner's later decision supersedes 'withheld'
    assert (_reason(before), _reason(held)) == (None, "agency_suspended")  # the suspension hold still needs a lift
    assert balance(b)["eligible_minor"] == 1500


def test_a_refund_follows_its_accrual_whatever_was_held_when_it_posted(portal):  # noqa: F811
    """Q3.3: a commission reversal is a ledger row of the same donation, subtracted whenever its accrual counts."""
    b, _, agency_id, aff = partner(portal, "ash-ref")
    did = eligible(agency_id, aff, 10000)
    assert _status(portal, agency_id, "suspend", "ash-ref", cause="admin_decision", note="second").status_code == 200
    with fixture_db() as conn:  # TEST-ONLY: a refund's commission reversal posted while the agency is suspended
        conn.execute("INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, "
                     "amount_minor, amount_inr_paise, provider, account, provider_payment_id, source_version, "
                     "reversed_target_minor, agreement_id, rate_bp, rule_digest) VALUES "
                     "(%s, gen_random_uuid(), 'component_reversal', 'commission', 'INR', 4000, 4000, 'razorpay', "
                     "'primary', 'pay_TESTholds80', 1, 0, %s, 300, md5('t'))", (did, aff))
    try:
        assert _reason(did) is None and balance(b)["eligible_minor"] == 6000
        with fixture_db() as conn:
            assert conn.execute("SELECT public.agency_commission_net_minor(%s)", (did,)).fetchone()[0] == 6000
    finally:
        with fixture_db() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER ledger_entries_append_only")
            conn.execute("DELETE FROM public.ledger_entries WHERE provider_payment_id = 'pay_TESTholds80'")
            conn.execute("ALTER TABLE public.ledger_entries ENABLE TRIGGER ledger_entries_append_only")


# ── races ──────────────────────────────────────────────────────────────────────────────────────────────────────────

def _race(agency_id: str, cause: str, actor: str, racer) -> dict:
    """Close the agency in an open transaction (the real definer, row lock held), start `racer` in a thread, check it
    waits, commit, and return what the racer saw."""
    result, done = {}, threading.Event()

    def run():
        try:
            result["value"] = racer()
        except Exception as exc:  # noqa: BLE001 - the racer's refusal is the result
            result["error"] = type(exc).__name__
        done.set()
    with db() as conn:
        conn.execute("BEGIN")
        assert conn.execute("SELECT public.agency_close(%s, %s, %s, 'race')",
                            (agency_id, actor, cause)).fetchone()[0] == "closed"
        worker = threading.Thread(target=run)
        worker.start()
        assert not done.wait(1.5), "the racer did not wait for the closure"
        conn.execute("COMMIT")
    worker.join(10)
    return result


def _session_row(account: str):
    import secrets

    from app.auth.tokens import sha256_hex

    def insert():
        with db("hyperchat_auth") as conn:
            conn.execute("INSERT INTO public.agency_sessions (id, account_id, token_hash, csrf_token_hash, "
                         "idle_expires_at, absolute_expires_at) VALUES (gen_random_uuid(), %s, %s, %s, "
                         "now() + interval '1 day', now() + interval '2 days')",
                         (account, sha256_hex(secrets.token_hex(16)), sha256_hex(secrets.token_hex(16))))
            return "inserted"
    return insert


@pytest.mark.parametrize("cause, expected", [("for_cause", {"error": "InsufficientPrivilege"}),
                                             ("agency_request", {"value": "inserted"})])
def test_a_sign_in_racing_a_closure_follows_the_closures_cause(portal, cause, expected):  # noqa: F811
    _, _, agency_id, _ = partner(portal, f"ash-rsi-{cause[:3]}")
    with fixture_db() as conn:
        account = conn.execute("SELECT id::text FROM public.agency_accounts WHERE agency_id = %s",
                               (agency_id,)).fetchone()[0]
    assert _race(agency_id, cause, _admin_id(portal, f"ash-rsi-{cause[:3]}-root"), _session_row(account)) == expected


def test_a_reset_racing_a_for_cause_closure_is_refused(portal):  # noqa: F811
    from app.auth.tokens import sha256_hex
    _, _, agency_id, _ = partner(portal, "ash-rrr")
    portal.post(FORGOT, json={"email": "ash-rrr" + DOMAIN}, headers=AGENCY)
    token = portal.app_state.auth.sender.sent[-1].text.splitlines()[3].split("token=", 1)[1]
    new_hash = hash_password("Racing-Pass-80")

    def redeem_():
        with db("hyperchat_auth") as conn:
            return conn.execute("SELECT o_result FROM public.agency_password_reset_redeem(%s, %s)",
                                (sha256_hex(token), new_hash)).fetchone()[0]
    assert _race(agency_id, "for_cause", _admin_id(portal, "ash-rrr-root"), redeem_) == {"value": "bad_token"}


def test_an_invoice_submission_racing_a_for_cause_closure_is_refused(portal, store):  # noqa: F811
    _, _, agency_id, aff = partner(portal, "ash-rin")
    eligible(agency_id, aff, 10000)
    assert threshold(portal, agency_id, 1000).status_code == 201
    with fixture_db() as conn:
        account = conn.execute("SELECT id FROM public.agency_accounts WHERE agency_id = %s", (agency_id,)).fetchone()[0]

    def submit_():
        with db() as conn:
            return conn.execute(
                "SELECT o_result FROM public.agency_invoice_submit(%s, %s, gen_random_uuid(), 'INR', 2000, 'R-1', "
                "current_date, 'Legal', NULL, 'Address', %s, 100, 'race-80-key', %s)",
                (agency_id, account, "c" * 64, "d" * 64)).fetchone()[0]
    assert _race(agency_id, "for_cause", _admin_id(portal, "ash-rin-root"), submit_) == {"value": "agency_inactive"}


def test_reinstatement_racing_the_owners_decision_never_slips_past_an_open_hold(portal):  # noqa: F811
    _, _, agency_id, _ = partner(portal, "ash-rri")
    assert _status(portal, agency_id, "suspend", "ash-rri", cause="for_cause", note="audit").status_code == 200
    hold = _open_hold(agency_id)
    actor = _admin_id(portal, "ash-rri-root2")
    assert _status(portal, agency_id, "reinstate", "ash-rri", note="early").status_code == 409  # the hold is open
    seen, waited = {}, threading.Event()

    def reinstate():
        with db() as conn:
            seen["value"] = conn.execute("SELECT public.agency_reinstate(%s, %s, 'after the decision')",
                                         (agency_id, actor)).fetchone()[0]
        waited.set()
    with fixture_db() as conn:
        conn.execute("BEGIN")
        conn.execute("INSERT INTO public.agency_for_cause_decisions (hold_id, decision, note) VALUES "
                     "(%s, 'released', 'deciding')", (hold,))  # holds the agency row and the advisory lock
        worker = threading.Thread(target=reinstate)
        worker.start()
        assert not waited.wait(1.5), "the reinstatement did not wait for the owner's decision"
        conn.execute("COMMIT")
    worker.join(10)
    assert seen == {"value": "reinstated"}  # it waited, then saw the committed decision: never a half-decided state
    # a second suspension racing the first waits for it, then sees it: nothing doubled
    result, done = {}, threading.Event()

    def suspend():
        with db() as conn:
            result["value"] = conn.execute("SELECT public.agency_suspend(%s, %s, 'for_cause', 'again')",
                                           (agency_id, actor)).fetchone()[0]
        done.set()
    with db() as conn:
        conn.execute("BEGIN")
        assert conn.execute("SELECT public.agency_suspend(%s, %s, 'admin_decision', 'first')",
                            (agency_id, actor)).fetchone()[0] == "suspended"
        worker = threading.Thread(target=suspend)
        worker.start()
        assert not done.wait(1.5)
        conn.execute("COMMIT")
    worker.join(10)
    assert result == {"value": "not_active"}
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.agency_status_events WHERE agency_id = %s "
                            "AND action = 'suspended'", (agency_id,)).fetchone()[0] == 2


# ── approval, submission and thresholds under holds (coordinator additions 2026-12-08) ─────────────────────────

def _approvable(app, local: str, amount: int = 7000) -> tuple:
    """An agency with 10000 eligible, a 7000 invoice under review and a payee verification (TEST-ONLY fixtures)."""
    b, headers, agency_id, aff = partner(app, local)
    eligible(agency_id, aff, 10000)
    assert threshold(app, agency_id, 1000).status_code == 201
    invoice = submit(b, headers, claim(upload(app, b, headers), amount, f"{local}-1")).json()["id"]
    a, h = admin(app, local + "-root")
    with fixture_db() as conn:
        conn.execute("UPDATE public.agency_invoices SET document_state = 'clean' WHERE id = %s", (invoice,))
    assert a.post(f"{ADMIN_INV}/{invoice}/decision", json={"action": "review"}, headers=h).status_code == 200
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.agency_payee_verifications (agency_id, evidence, verified_by, country_code, "
                     "legal_name, registered_address, payout_method, account_last4, bank_code) SELECT g.id, "
                     "'{\"fixture\": true}', %s, g.country_code, 'Northwind Talent LLP', '1 MG Road', 'bank_transfer', "
                     "'1234', 'HDFC0001234' FROM public.agencies g WHERE g.id = %s",
                     (make_user(local + "-ver" + DOMAIN, role="admin"), agency_id))  # complete since 0104
    return b, headers, agency_id, aff, invoice, a, h


def test_approval_needs_the_balance_to_still_cover_the_invoice_and_reject_always_works(portal, store):  # noqa: F811
    b, _, agency_id, aff, invoice, a, h = _approvable(portal, "ash-cov")
    assert a.post(f"{AFF}/{aff}/terminate", json={"cause": "for_cause", "note": "breach"}, headers=h).status_code == 200
    assert balance(b)["available_minor"] == -7000  # the partnership hold took the eligible amount away
    r = a.post(f"{ADMIN_INV}/{invoice}/decision", json={"action": "approve"}, headers=h)
    assert (r.status_code, r.json()["error"][:40]) == (409, "The agency's balance no longer covers th")
    r = a.post(f"{ADMIN_INV}/{invoice}/decision", json={"action": "reject", "reason": "hold"}, headers=h)
    assert r.status_code == 200 and r.json()["state"] == "rejected"


def test_an_agency_wide_hold_refuses_submission_neutrally_and_approval_for_the_admin(portal, store):  # noqa: F811
    b, headers, agency_id, aff, invoice, a, h = _approvable(portal, "ash-neu", amount=2000)
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.agency_for_cause_holds (agency_id, opened_by, note) VALUES "
                     "(%s, 'owner', 'investigation')", (agency_id,))
    r = submit(b, headers, claim(upload(portal, b, headers), 1000, "ash-neu-2"))
    assert (r.status_code, r.json()["code"], r.json()["error"]) == (409, "invoicing_on_hold",
                                                                    "Invoicing is on hold for this agency")
    r = a.post(f"{ADMIN_INV}/{invoice}/decision", json={"action": "approve"}, headers=h)
    assert (r.status_code, r.json()["error"][:28]) == (409, "A for-cause hold is open on ")
    assert a.post(f"{ADMIN_INV}/{invoice}/decision", json={"action": "reject", "reason": "hold"},
                  headers=h).status_code == 200


def test_opening_a_hold_racing_an_approval_is_seen_by_it(portal, store):  # noqa: F811
    _, _, agency_id, _, invoice, _, _ = _approvable(portal, "ash-hra")
    actor = _admin_id(portal, "ash-hra-dec")
    result, done = {}, threading.Event()

    def approve():
        with db() as conn:
            result["value"] = conn.execute("SELECT o_result FROM public.agency_invoice_decide(%s, %s, 'approve', NULL)",
                                           (invoice, actor)).fetchone()[0]
        done.set()
    with fixture_db() as conn:
        conn.execute("BEGIN")
        conn.execute("INSERT INTO public.agency_for_cause_holds (agency_id, opened_by, note) VALUES "
                     "(%s, 'owner', 'race')", (agency_id,))  # the agency row, then the advisory lock
        worker = threading.Thread(target=approve)
        worker.start()
        assert not done.wait(1.5), "the approval did not wait for the hold"
        conn.execute("COMMIT")
    worker.join(10)
    assert result == {"value": "for_cause_hold"}


def test_a_restricted_agency_can_get_a_threshold_and_a_for_cause_one_cannot(portal):  # noqa: F811
    _, _, agency_id, _ = partner(portal, "ash-thr")
    assert _status(portal, agency_id, "close", "ash-thr", cause="admin_decision", note="ended").status_code == 200
    assert threshold(portal, agency_id, 500).status_code == 201
    _, _, other, _ = partner(portal, "ash-thr2")
    assert _status(portal, other, "close", "ash-thr2", cause="for_cause", note="breach").status_code == 200
    assert threshold(portal, other, 500).status_code == 409


def test_a_refund_on_a_blocked_accrual_counts_neither_it_nor_its_reversal(portal):  # noqa: F811
    b, _, agency_id, aff = partner(portal, "ash-bref")
    counted = eligible(agency_id, aff, 1000)
    blocked = _held(agency_id, aff, 5000, "agency_suspended")
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, "
                     "amount_minor, amount_inr_paise, provider, account, provider_payment_id, source_version, "
                     "reversed_target_minor, agreement_id, rate_bp, rule_digest) VALUES "
                     "(%s, gen_random_uuid(), 'component_reversal', 'commission', 'INR', 2000, 2000, 'razorpay', "
                     "'primary', 'pay_TESTholds80b', 1, 0, %s, 300, md5('t'))", (blocked, aff))
    try:
        assert (_reason(counted), _reason(blocked)) == (None, "agency_suspended")
        assert balance(b)["eligible_minor"] == 1000  # not 1000 - 2000: the blocked refund is out with its accrual
    finally:
        with fixture_db() as conn, conn.transaction():
            conn.execute("ALTER TABLE public.ledger_entries DISABLE TRIGGER ledger_entries_append_only")
            conn.execute("DELETE FROM public.ledger_entries WHERE provider_payment_id = 'pay_TESTholds80b'")
            conn.execute("ALTER TABLE public.ledger_entries ENABLE TRIGGER ledger_entries_append_only")


# ── review round: access after a decided hold, and decision time (coordinator 2026-12-08) ──────────────────────

def _access(agency_id: str) -> str:
    with fixture_db() as conn:
        return conn.execute("SELECT public.agency_portal_access(%s)", (agency_id,)).fetchone()[0]


@pytest.mark.parametrize("decision, reinstate, expected", [("released", True, "restricted"),
                                                         ("withheld", True, "restricted"),
                                                         ("withheld", False, "none")])
def test_a_closure_on_request_after_a_decided_hold(portal, decision, reinstate, expected):  # noqa: F811
    local = f"ash-acc-{decision[:3]}{int(reinstate)}"
    _, _, agency_id, aff = partner(portal, local)
    before = eligible(agency_id, aff, 1000)
    assert _status(portal, agency_id, "suspend", local, cause="for_cause", note="audit").status_code == 200
    _decide(_open_hold(agency_id), decision)
    if reinstate:
        assert _status(portal, agency_id, "reinstate", local, note="decided").status_code == 200
    assert _status(portal, agency_id, "close", local, cause="agency_request", note="ended").status_code == 200
    assert _access(agency_id) == expected
    assert (_login(portal, local + DOMAIN)[1].status_code == 200) is (expected == "restricted")
    if decision == "withheld":
        assert _reason(before) == "withheld"  # restricted access gives nothing withheld back


def test_a_decision_that_waited_withholds_what_was_posted_while_it_waited(portal):  # noqa: F811
    _, _, agency_id, aff = partner(portal, "ash-wait")
    assert _status(portal, agency_id, "suspend", "ash-wait", cause="for_cause", note="audit").status_code == 200
    hold = _open_hold(agency_id)
    done = threading.Event()

    def decide():
        _decide(hold, "withheld")
        done.set()
    with fixture_db() as conn:
        conn.execute("BEGIN")
        conn.execute("SELECT pg_advisory_xact_lock(1634299497, hashtext(%s::text))", (agency_id,))  # 0074's lock
        worker = threading.Thread(target=decide)
        worker.start()
        assert not done.wait(1.5), "the decision did not wait for the lock"
        during = eligible(agency_id, aff, 700)  # posted while the decision waits
        conn.execute("COMMIT")
    worker.join(10)
    assert _reason(during) == "withheld"  # the decision is dated after its locks, so the accrual falls before it


def test_the_active_at_checkout_basis_lifts_only_affiliation_not_active_and_waits_for_g7(portal):  # noqa: F811
    """A donation checked out while the partnership was active but posted after its termination is held as
    'affiliation_not_active' (the poster reads the state at posting). Only this basis lifts that reason, nothing else,
    and only with the G7 proof, which the seam refuses today."""
    _, _, agency_id, aff = partner(portal, "ash-aac")
    late = _held(agency_id, aff, 3000, "affiliation_not_active")
    suspended_row = _held(agency_id, aff, 1000, "agency_suspended")
    with pytest.raises(Exception, match="not proven active at checkout"):  # the G7 seam: refused today
        _lift(agency_id, "active_at_checkout", [late], 1, 3000)
    with pytest.raises(Exception, match="never lifts"):  # this basis lifts nothing but affiliation_not_active
        _lift(agency_id, "active_at_checkout", [suspended_row], 1, 1000)
    with pytest.raises(Exception, match="basis"):  # it takes no status event and no decision
        _lift(agency_id, "active_at_checkout", [late], 1, 3000, event=str(uuid.uuid4()))
    with pytest.raises(Exception, match="basis"):
        _lift(agency_id, "active_at_checkout", [late], 1, 3000, decision=str(uuid.uuid4()))
    assert _status(portal, agency_id, "suspend", "ash-aac", cause="admin_decision", note="pause").status_code == 200
    with pytest.raises(Exception, match="basis"):  # not for a suspended agency
        _lift(agency_id, "active_at_checkout", [late], 1, 3000)
    assert _reason(late) == "affiliation_not_active"
