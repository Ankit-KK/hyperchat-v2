"""Partner Program (migration 0080): suspension and reinstatement (OD-P4), the OD-P5 restricted portal and for-cause
holds, the owner-only decision and release records, and the races between a closure and a sign-in, a reset redemption
or an invoice submission, and between reinstatement and an open hold. Real app, scratch database, synthetic rows; the
accruals and eligibility markers are TEST-ONLY fixtures written as the owner (as in test_agency_invoicing_db)."""

import itertools
import uuid
import threading

import psycopg
import pytest

from app.auth.passwords import hash_password
from tests.agency.test_agency_commission_rates_db import admin
from tests.agency.test_agency_invoicing_db import (
    INV,
    balance,
    eligible,
    partner,
    store,  # noqa: F401 - fixture
    threshold,
)
from tests.agency.test_agency_portal_db import AGENCY, portal  # noqa: F401 - fixture
from tests.integration import DOMAIN, PASSWORD, db, fixture_db, new_browser, requires_db

pytestmark = requires_db
AG = "/api/v1/admin/agencies"
REFUSED = psycopg.errors.InsufficientPrivilege
LOGIN, FORGOT, RESET = ("/api/v1/agency/auth/login", "/api/v1/agency/auth/password/forgot",
                        "/api/v1/agency/auth/password/reset")


_SEQ = itertools.count()


def _status(app, agency_id: str, action: str, local: str, **body):
    a, h = admin(app, f"{local}-adm{next(_SEQ)}")  # a fresh admin per call (an email is unique)
    return a.post(f"{AG}/{agency_id}/{action}", json=body, headers=h)


def _admin_id(app, local: str) -> str:
    admin(app, local)
    with fixture_db() as conn:
        return conn.execute("SELECT id::text FROM public.users WHERE email = %s", (local + DOMAIN,)).fetchone()[0]


@pytest.fixture(autouse=True)
def _fresh_limits():
    with fixture_db() as conn:
        conn.execute("DELETE FROM public.rate_limits WHERE endpoint LIKE 'agency-auth:%'")
    yield


def _login(app, email: str):
    b = new_browser(app)
    return b, b.post(LOGIN, json={"email": email, "password": PASSWORD}, headers=AGENCY)


def _open_hold(agency_id: str) -> str | None:
    with fixture_db() as conn:
        row = conn.execute("SELECT h.id::text FROM public.agency_for_cause_holds h WHERE h.agency_id = %s AND NOT EXISTS "
                           "(SELECT 1 FROM public.agency_for_cause_decisions d WHERE d.hold_id = h.id)",
                           (agency_id,)).fetchone()
    return row[0] if row else None


def _decide(hold: str, decision: str) -> str:
    with fixture_db() as conn:  # the owner: the only writer (no runtime role can)
        return conn.execute("INSERT INTO public.agency_for_cause_decisions (hold_id, decision, note) VALUES "
                            "(%s, %s, 'owner decision (test)') RETURNING id::text", (hold, decision)).fetchone()[0]


def _event(agency_id: str, action: str) -> str:
    with fixture_db() as conn:
        return conn.execute("SELECT id::text FROM public.agency_status_events WHERE agency_id = %s AND action = %s "
                            "ORDER BY created_at DESC LIMIT 1", (agency_id, action)).fetchone()[0]


def _release(agency_id: str, basis: str, event: str | None = None, decision: str | None = None):
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.agency_commission_hold_releases (agency_id, basis, status_event_id, "
                     "decision_id, note) VALUES (%s, %s, %s, %s, 'release (test)')", (agency_id, basis, event, decision))


def _held(agency_id: str, aff: str, minor: int, reason: str) -> str:
    """TEST-ONLY: an accrual posted on hold for `reason`, marked eligible (as the future F3 writer would)."""
    did = str(uuid.uuid4())
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.agency_commission_accruals (donation_id, affiliation_id, agency_id, streamer_id, "
                     "currency, rate_bp, fee_bp, applied_bp, amount_minor, amount_inr_paise, state, hold_reason, "
                     "ledger_entry_id) VALUES (%s, %s, %s, gen_random_uuid(), 'INR', 300, 1100, 300, %s, %s, 'on_hold', "
                     "%s, (SELECT COALESCE(max(ledger_entry_id), 0) + 900000000 FROM public.agency_commission_accruals))",
                     (did, aff, agency_id, minor, minor, reason))
        conn.execute("INSERT INTO public.agency_commission_eligibility (donation_id, evidence, recorded_by) "
                     "VALUES (%s, '{\"fixture\": true}', 'test')", (did,))
    return did


def _countable(did: str) -> bool:
    with fixture_db() as conn:
        return conn.execute("SELECT public.agency_commission_countable(%s)", (did,)).fetchone()[0]


# ── suspension and reinstatement ─────────────────────────────────────────────────────────────────────────────────

def test_a_suspended_agency_keeps_its_portal_but_cannot_invoice_until_reinstated(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "ash-susp")
    assert _status(portal, agency_id, "suspend", "ash-susp", cause="admin_decision", note=" ").status_code == 400
    r = _status(portal, agency_id, "suspend", "ash-susp", cause="admin_decision", note="contract review")
    assert r.status_code == 200 and r.json()["agency"]["status"] == "suspended"
    assert r.json()["agency"]["for_cause_hold_open"] is False
    assert b.get("/api/v1/agency/dashboard", headers=AGENCY).status_code == 200  # OD-P4: the portal stays
    up = b.post(f"{INV}/documents", json={"size": 100}, headers=headers)
    assert (up.status_code, up.json()["error"]) == (409, "A suspended or closed agency cannot submit invoices")
    again = _status(portal, agency_id, "suspend", "ash-susp2", cause="admin_decision", note="twice")
    assert (again.status_code, again.json()["error"]) == (409, "Only an active agency can be suspended")
    r = _status(portal, agency_id, "reinstate", "ash-susp", note="review done")
    assert r.status_code == 200 and r.json()["agency"]["status"] == "active"
    assert _status(portal, agency_id, "reinstate", "ash-susp2", note="twice").status_code == 409
    with fixture_db() as conn:
        assert [r[0] for r in conn.execute("SELECT action FROM public.agency_status_events WHERE agency_id = %s "
                                           "ORDER BY created_at", (agency_id,))] == ["suspended", "reinstated"]
    assert b.post(f"{INV}/documents", json={"size": 100}, headers=headers).status_code == 201


def test_a_for_cause_suspension_opens_a_hold_only_the_owners_decision_lifts(portal):  # noqa: F811
    _, _, agency_id, _ = partner(portal, "ash-fc")
    r = _status(portal, agency_id, "suspend", "ash-fc", cause="for_cause", note="suspected fraud")
    assert r.json()["agency"]["for_cause_hold_open"] is True
    hold = _open_hold(agency_id)
    refused = _status(portal, agency_id, "reinstate", "ash-fc", note="too early")
    assert (refused.status_code, refused.json()["error"]) == (
        409, "A for-cause hold is open: only the owner's recorded decision can lift it")
    for role in ("hyperchat_app", "hyperchat_auth", "hyperchat_worker"):  # no runtime role writes a decision
        with db(role) as conn, pytest.raises(REFUSED):
            conn.execute("INSERT INTO public.agency_for_cause_decisions (hold_id, decision, note) VALUES "
                         "(%s, 'released', 'x')", (hold,))
    with fixture_db() as conn:
        did = conn.execute("INSERT INTO public.agency_for_cause_decisions (hold_id, decision, note, recorded_by, "
                           "created_at) VALUES (%s, 'released', '  cleared after audit ', 'someone-else', "
                           "'2020-01-01') RETURNING recorded_by, created_at > now() - interval '1 minute', note",
                           (hold,)).fetchone()
        assert did[1] is True and did[2] == "cleared after audit" and did[0] != "someone-else"  # audit fields are ours
        with pytest.raises(psycopg.errors.UniqueViolation):  # one decision per hold
            conn.execute("INSERT INTO public.agency_for_cause_decisions (hold_id, decision, note) VALUES "
                         "(%s, 'withheld', 'x')", (hold,))
        with pytest.raises(Exception, match="append-only|cannot be"):  # final, for the owner too
            conn.execute("UPDATE public.agency_for_cause_decisions SET decision = 'withheld' WHERE hold_id = %s", (hold,))
    assert _open_hold(agency_id) is None
    assert _status(portal, agency_id, "reinstate", "ash-fc", note="cleared").status_code == 200


# ── the shared access rule: restricted portal and for-cause lockout ─────────────────────────────────────────────────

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
    # for cause: no sign-in, no reset link, nothing served; a hold is open
    _, _, other, _ = partner(portal, "ash-fcc")
    assert _status(portal, other, "close", "ash-fcc", cause="for_cause", note="breach").status_code == 200
    assert _login(portal, "ash-fcc" + DOMAIN)[1].status_code == 401
    sent = len(portal.app_state.auth.sender.sent)
    assert portal.post(FORGOT, json={"email": "ash-fcc" + DOMAIN}, headers=AGENCY).status_code == 202
    assert len(portal.app_state.auth.sender.sent) == sent
    assert _open_hold(other) is not None
    with fixture_db() as conn:
        assert conn.execute("SELECT public.agency_portal_access(%s), public.agency_funds_hold(%s)",
                            (other, other)).fetchone() == ("none", "for_cause_hold")
        assert conn.execute("SELECT public.agency_portal_access(%s), public.agency_funds_hold(%s)",
                            (agency_id, agency_id)).fetchone() == ("restricted", None)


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


# ── releases, withholding and the balance ──────────────────────────────────────────────────────────────────────

def test_releases_lift_only_their_holds_and_never_a_pre_activation_one(portal, store):  # noqa: F811
    b, headers, agency_id, aff = partner(portal, "ash-rel")
    active = eligible(agency_id, aff, 1000)
    pre_activation = _held(agency_id, aff, 2000, "affiliation_not_active")
    assert _status(portal, agency_id, "suspend", "ash-rel", cause="admin_decision", note="pause").status_code == 200
    during = _held(agency_id, aff, 4000, "agency_suspended")
    assert (_countable(active), _countable(pre_activation), _countable(during)) == (True, False, False)
    with pytest.raises(Exception, match="basis"):  # not reinstated yet
        _release(agency_id, "reinstatement", event=_event(agency_id, "suspended"))
    with pytest.raises(Exception, match="basis"):  # not closed
        _release(agency_id, "closure_not_for_cause", event=_event(agency_id, "suspended"))
    for role in ("hyperchat_app", "hyperchat_worker"):
        with db(role) as conn, pytest.raises(REFUSED):
            conn.execute("INSERT INTO public.agency_commission_hold_releases (agency_id, basis, status_event_id, note) "
                         "VALUES (%s, 'reinstatement', NULL, 'x')", (agency_id,))
    assert _status(portal, agency_id, "reinstate", "ash-rel", note="resumed").status_code == 200
    _release(agency_id, "reinstatement", event=_event(agency_id, "reinstated"))
    after = _held(agency_id, aff, 8000, "agency_suspended")  # posted after the release: not covered by it
    assert (_countable(during), _countable(pre_activation), _countable(after)) == (True, False, False)
    assert balance(b)["eligible_minor"] == 5000  # 1000 accrued + 4000 released; never the pre-activation 2000


def test_a_withheld_decision_keeps_earlier_commission_out_for_good_and_a_released_one_lets_it_back(portal):  # noqa: F811
    _, _, agency_id, aff = partner(portal, "ash-wh")
    before = eligible(agency_id, aff, 1000)
    assert _status(portal, agency_id, "suspend", "ash-wh", cause="for_cause", note="audit").status_code == 200
    held = _held(agency_id, aff, 3000, "agency_suspended")
    with pytest.raises(Exception, match="for-cause hold is open"):
        _release(agency_id, "reinstatement", event=_event(agency_id, "suspended"))
    _decide(_open_hold(agency_id), "withheld")
    assert (_countable(before), _countable(held)) == (False, False)  # recorded, never deleted, never counted
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.agency_commission_accruals WHERE agency_id = %s",
                            (agency_id,)).fetchone()[0] == 2
    _, _, other, aff2 = partner(portal, "ash-rl")
    kept = eligible(other, aff2, 1000)
    assert _status(portal, other, "close", "ash-rl", cause="for_cause", note="audit").status_code == 200
    closed_hold = _held(other, aff2, 2000, "agency_closed")
    decision = _decide(_open_hold(other), "released")
    _release(other, "for_cause_decision", decision=decision)
    assert (_countable(kept), _countable(closed_hold)) == (True, True)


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

    def redeem():
        with db("hyperchat_auth") as conn:
            return conn.execute("SELECT o_result FROM public.agency_password_reset_redeem(%s, %s)",
                                (sha256_hex(token), new_hash)).fetchone()[0]
    assert _race(agency_id, "for_cause", _admin_id(portal, "ash-rrr-root"), redeem) == {"value": "bad_token"}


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
    with fixture_db() as conn:
        conn.execute("BEGIN")
        conn.execute("INSERT INTO public.agency_for_cause_decisions (hold_id, decision, note) VALUES "
                     "(%s, 'released', 'deciding')", (hold,))
        # not committed: the reinstatement sees the hold still open and refuses, never a half-decided state
        assert _status(portal, agency_id, "reinstate", "ash-rri", note="early").status_code == 409
        conn.execute("COMMIT")
    assert _status(portal, agency_id, "reinstate", "ash-rri", note="decided").status_code == 200
    # and a for-cause suspension racing a reinstatement waits for it, then suspends with a new hold
    actor = _admin_id(portal, "ash-rri-root2")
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
    assert result == {"value": "not_active"}  # the second suspension saw the first, nothing doubled
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.agency_status_events WHERE agency_id = %s "
                            "AND action = 'suspended'", (agency_id,)).fetchone()[0] == 2
