"""Migration 0082 (OD-P9; owner 2026-12-08): PAN identity matching, prepared and disabled. A match on approved
creators opens one case for the owner's manual review and changes nothing else; only the named reviewer resolves it,
with a step-up grant even in draft; the verdict for G7 never says 'none' without full coverage. Synthetic PANs and
digests only (TEST-ONLY); the policy is enabled and reset by this file's fixture."""

import hashlib
import logging
import threading

import psycopg
import pytest

from app.kyc.identity import CONTEXT, IdentityKey, normalize_pan, pan_from_decision
from tests.integration import DOMAIN, db, fixture_db, requires_db
from tests.kyc.test_kyc_db import kyc, owner, start  # noqa: F401 (kyc: the fixture)
from tests.kyc.test_kyc_pan_db import PAN, approve
from tests.stepup.test_stepup_db import enrolled, grant, verifier  # noqa: F401 (verifier: the fixture)

pytestmark = requires_db
REFUSED = psycopg.errors.InsufficientPrivilege
KEY = IdentityKey("test-only", b"k" * 32)
SYNTHETIC = "ABCDE1234F"  # the test fixtures' document_number (test_kyc_pan_db.decision)
TABLES = ("kyc_identity_match_resolutions", "kyc_identity_match_cases", "kyc_identity_fingerprints")


@pytest.fixture
def matching(kyc):  # noqa: F811
    with fixture_db() as conn:
        conn.execute("UPDATE public.kyc_identity_matching_policy SET enabled = true, key_id = 'test-only'")
    yield kyc
    with fixture_db() as conn, conn.transaction():
        for t in TABLES:
            conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER {t}_append_only")
            conn.execute(f"DELETE FROM public.{t}")
            conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER {t}_append_only")
        conn.execute("UPDATE public.kyc_identity_matching_policy SET enabled = false, key_id = NULL, "
                     "reviewer_user_id = NULL")


def verified(app, name: str) -> tuple[str, str]:
    """(user id, Didit session id): a creator owner with a signed, current, PAN-verified approval."""
    headers, uid = owner(app, name)
    sid = start(app, headers)["session_id"]
    assert approve(app, uid, sid, PAN) == "applied"
    return uid, sid


def record(sid: str, digest: str, key_id: str = "test-only") -> str:
    with db() as conn:
        return conn.execute("SELECT public.kyc_identity_fingerprint_record(%s, %s, %s)",
                            (sid, key_id, digest)).fetchone()[0]


def cases(*users: str) -> list[tuple]:
    with fixture_db() as conn:
        return conn.execute("SELECT k.user_low::text, k.user_high::text, r.decision FROM public.kyc_identity_match_cases k "
                            "LEFT JOIN public.kyc_identity_match_resolutions r ON r.case_id = k.id "
                            "WHERE k.user_low = ANY(%s::uuid[]) OR k.user_high = ANY(%s::uuid[]) ORDER BY k.opened_at",
                            (list(users), list(users))).fetchall()


def accounts(*users: str) -> list:
    """Every row of both accounts that a match must never touch."""
    with fixture_db() as conn:
        out = []
        for sql in ("SELECT to_jsonb(u) FROM public.users u WHERE id = ANY(%s::uuid[]) ORDER BY id",
                    "SELECT to_jsonb(s) FROM public.streamers s WHERE user_id = ANY(%s::uuid[]) ORDER BY id",
                    "SELECT to_jsonb(k) FROM public.kyc_sessions k WHERE user_id = ANY(%s::uuid[]) ORDER BY id",
                    "SELECT to_jsonb(h) FROM public.kyc_payout_holds h WHERE user_id = ANY(%s::uuid[]) ORDER BY id",
                    "SELECT to_jsonb(a) FROM public.user_signups a JOIN public.streamers s ON s.id = a.streamer_id "
                    "WHERE s.user_id = ANY(%s::uuid[]) ORDER BY a.id",
                    "SELECT to_jsonb(x) FROM public.sessions x WHERE user_id = ANY(%s::uuid[]) ORDER BY id"):
            out.append(conn.execute(sql, (list(users),)).fetchall())
        return out


def verdict_for(uid: str) -> str:
    """agency_identity_verdict for a synthetic approved application of this user's creator (owner only)."""
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        signup = conn.execute("INSERT INTO public.user_signups (name, email, mobile_number, review_status, "
                              "email_confirmed_at, streamer_id) SELECT 'V', 'verdict-' || gen_random_uuid() || %s, "
                              "'+91 90000 82828', 'approved', now(), s.id FROM public.streamers s WHERE s.user_id = %s "
                              "AND NOT EXISTS (SELECT 1 FROM public.user_signups a WHERE a.streamer_id = s.id) LIMIT 1 "
                              "RETURNING id", (DOMAIN, uid)).fetchone()[0]
        return conn.execute("SELECT public.agency_identity_verdict(%s)", (signup,)).fetchone()[0]


D = KEY.digest(SYNTHETIC)


# ── the HMAC, the PAN rule and the inert default ────────────────────────────────────────────────────────────────

def test_the_pan_is_normalized_strictly_and_the_hmac_is_bound_to_its_purpose():
    assert normalize_pan("  abcde1234f ") == "ABCDE1234F"
    for bad in ("ABCDE1234", "ABCD11234F", "ABCDE1234F1", "ABC DE1234F", None, 1234):
        assert normalize_pan(bad) is None
    assert KEY.digest(" abcde1234f") == D
    assert D != hashlib.sha256(b"ABCDE1234F").hexdigest()
    assert D == __import__("hmac").new(b"k" * 32, CONTEXT + b"ABCDE1234F", hashlib.sha256).hexdigest()
    assert "k" * 32 not in repr(KEY)
    two = {"status": "Approved", "id_verifications": [{"status": "Approved", "document_number": "ABCDE1234F"},
                                                     {"status": "Approved", "document_number": "ZZZZZ9999Z"}]}
    assert pan_from_decision(two) is None  # disagreeing documents: none
    assert pan_from_decision({"decision": {**two, "id_verifications": two["id_verifications"][:1]}}) == SYNTHETIC


def test_disabled_by_default_nothing_is_recorded_and_the_verdict_is_unavailable(kyc):  # noqa: F811
    uid, sid = verified(kyc, "idm-off")
    with fixture_db() as conn:
        assert conn.execute("SELECT enabled, key_id, reviewer_user_id FROM public.kyc_identity_matching_policy"
                            ).fetchone() == (False, None, None)
    assert record(sid, D) == "disabled"
    assert verdict_for(uid) == "unavailable"
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.kyc_identity_fingerprints").fetchone()[0] == 0


# ── a match opens one case and nothing else ──────────────────────────────────────────────────────────────────────

def test_a_match_opens_one_case_and_both_accounts_stay_exactly_as_they_were(matching):
    a, sid_a = verified(matching, "idm-a")
    b, sid_b = verified(matching, "idm-b")
    assert record(sid_a, D) == "recorded" and cases(a, b) == []
    before = accounts(a, b)
    assert record(sid_b, D) == "recorded"
    assert cases(a, b) == [(min(a, b), max(a, b), None)]
    assert accounts(a, b) == before  # no status, page, payout, KYC, login or application change
    assert record(sid_b, D) == "kept" and record(sid_a, D) == "kept"  # repeating never opens another
    assert len(cases(a, b)) == 1
    assert record(sid_a, "0" * 63) == "bad_request" and record(sid_a, D, key_id="other") == "disabled"


def test_two_matching_users_recorded_at_the_same_moment_open_exactly_one_case(matching):
    a, sid_a = verified(matching, "idm-ra")
    b, sid_b = verified(matching, "idm-rb")
    barrier, out = threading.Barrier(2), {}

    def go(sid):
        barrier.wait()
        out[sid] = record(sid, D)
    threads = [threading.Thread(target=go, args=(s,)) for s in (sid_b, sid_a)]  # the other order too
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(out.values()) == ["recorded", "recorded"] and len(cases(a, b)) == 1


# ── resolution: the named reviewer only, with a grant, recorded once ─────────────────────────────────────────────

def _resolve(v, uid, sid, auth, case_id, decision, reason="checked the two PAN cards by hand") -> str:
    g = grant(v, uid, sid, auth, {"action": "kyc.identity_match.resolve", "target": f"identity-match-case:{case_id}",
                                  "params": {"decision": decision}})
    with db() as conn, conn.transaction(force_rollback=False):
        conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)",
                     (g["grant_id"], uid, sid, g["action"], g["target"], g["params_hash"]))
        return conn.execute("SELECT public.kyc_identity_match_resolve(%s, %s, %s)",
                            (case_id, decision, reason)).fetchone()[0]


def _case_id(a: str, b: str) -> str:
    with fixture_db() as conn:
        return conn.execute("SELECT id::text FROM public.kyc_identity_match_cases WHERE user_low = %s AND user_high = %s "
                            "ORDER BY opened_at DESC LIMIT 1", (min(a, b), max(a, b))).fetchone()[0]


def test_only_the_named_reviewer_resolves_with_a_grant_and_the_decision_changes_nothing_else(matching, verifier):  # noqa: F811
    a, sid_a = verified(matching, "idm-ra2")
    b, sid_b = verified(matching, "idm-rb2")
    record(sid_a, D)
    record(sid_b, D)
    case_id = _case_id(a, b)
    reviewer, r_sid, r_auth = enrolled(verifier, "idm-reviewer")
    other, o_sid, o_auth = enrolled(verifier, "idm-other-admin")
    with db() as conn:  # draft enforcement, no grant: still refused
        assert conn.execute("SELECT public.kyc_identity_match_resolve(%s, 'different_people', 'no grant here at all')",
                            (case_id,)).fetchone()[0] == "reviewer_unset"
    with fixture_db() as conn:
        conn.execute("UPDATE public.kyc_identity_matching_policy SET reviewer_user_id = %s", (reviewer,))
    with db() as conn:
        assert conn.execute("SELECT public.kyc_identity_match_resolve(%s, 'different_people', 'no grant here at all')",
                            (case_id,)).fetchone()[0] == "step_up_required"
    with fixture_db() as conn:  # the reviewer not an active admin: nobody resolves
        conn.execute("UPDATE public.users SET is_active = false WHERE id = %s", (reviewer,))
    with db() as conn:
        assert conn.execute("SELECT public.kyc_identity_match_resolve(%s, 'different_people', 'no grant here at all')",
                            (case_id,)).fetchone()[0] == "reviewer_inactive"
    with fixture_db() as conn:
        conn.execute("UPDATE public.users SET is_active = true WHERE id = %s", (reviewer,))
    assert _resolve(verifier, other, o_sid, o_auth, case_id, "different_people") == "not_reviewer"
    before = accounts(a, b)
    assert _resolve(verifier, reviewer, r_sid, r_auth, case_id, "different_people") == "resolved"
    assert accounts(a, b) == before
    assert cases(a, b) == [(min(a, b), max(a, b), "different_people")]
    assert _resolve(verifier, reviewer, r_sid, r_auth, case_id, "same_person") == "not_open"
    with fixture_db() as conn:
        row = conn.execute("SELECT reviewer_user_id::text, reason FROM public.kyc_identity_match_resolutions "
                           "WHERE case_id = %s", (case_id,)).fetchone()
    assert row == (reviewer, "checked the two PAN cards by hand")


def test_reopening_follows_the_decision_and_the_verdict_reads_the_fingerprints_live(matching, verifier):  # noqa: F811
    a, sid_a = verified(matching, "idm-va")
    b, sid_b = verified(matching, "idm-vb")
    c, sid_c = verified(matching, "idm-vc")
    record(sid_c, KEY.digest("QQQQQ1111Q"))  # a third, distinct creator: covered, no match
    record(sid_a, D)
    assert verdict_for(a) == "unavailable"  # b is a KYC-approved creator owner without a fingerprint yet
    record(sid_b, D)
    assert verdict_for(a) == "ambiguous"  # the case is open
    reviewer, r_sid, r_auth = enrolled(verifier, "idm-vreviewer")
    with fixture_db() as conn:
        conn.execute("UPDATE public.kyc_identity_matching_policy SET reviewer_user_id = %s", (reviewer,))
    assert _resolve(verifier, reviewer, r_sid, r_auth, _case_id(a, b), "different_people") == "resolved"
    assert verdict_for(a) == "none" and verdict_for(c) == "none"
    # the decision covers the pair for this PAN under this key: b's re-verification with it is no new evidence
    assert _again(matching, b, D) == "recorded" and len(cases(a, b)) == 1 and verdict_for(a) == "none"
    # a different shared PAN is: a new case
    E = KEY.digest("ZZZZZ9999Z")
    assert _again(matching, a, E) == "recorded" and _again(matching, b, E) == "recorded"
    assert [x[2] for x in cases(a, b)] == ["different_people", None]
    assert verdict_for(a) == "ambiguous"
    assert _resolve(verifier, reviewer, r_sid, r_auth, _case_id(a, b), "same_person") == "resolved"
    assert verdict_for(a) == "match" and verdict_for(b) == "match"
    assert _again(matching, a, E) == "recorded" and len(cases(a, b)) == 2  # yearly: same_person stays resolved
    with fixture_db() as conn:  # a new key: older fingerprints stop matching
        conn.execute("UPDATE public.kyc_identity_matching_policy SET key_id = 'test-only-2'")
    assert verdict_for(a) == "unavailable"


# ── no role, agency or log sees a digest ─────────────────────────────────────────────────────────────────────────

def test_the_webhook_records_with_the_owners_key_and_no_pan_or_digest_leaks(matching, caplog):
    from tests.integration import new_browser, signed_in
    matching.app_state.kyc.identity = KEY
    caplog.set_level(logging.DEBUG)
    try:
        a, _ = verified(matching, "idm-wa")
        b, _ = verified(matching, "idm-wb")
    finally:
        matching.app_state.kyc.identity = None
    assert len(cases(a, b)) == 1
    boss = new_browser(matching)
    bh = signed_in(boss, "idm-w-boss" + DOMAIN, role="admin")
    r = boss.get("/api/v1/admin/kyc/identity-matches", headers=bh)
    assert r.status_code == 200 and any(c["user_low"] == min(a, b) for c in r.json()["cases"])
    for text in (r.text, caplog.text):
        assert SYNTHETIC not in text and D not in text
    assert matching.get("/api/v1/admin/kyc/identity-matches").status_code in (401, 403)
    r = boss.post(f"/api/v1/admin/kyc/identity-matches/{_case_id(a, b)}/resolve", headers=bh,
                  json={"decision": "same_person", "reason": "draft mode but still needs a grant"})
    assert r.status_code == 403 and r.json()["reason"] == "step_up_required"
    for role in ("hyperchat_app", "hyperchat_worker", "hyperchat_readonly", "hyperchat_auth"):
        for t in ("kyc_identity_fingerprints", "kyc_identity_match_cases", "kyc_identity_matching_policy"):
            with pytest.raises(REFUSED), db(role) as conn:
                conn.execute(f"SELECT * FROM public.{t}")
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("SELECT public.agency_identity_verdict(gen_random_uuid())")
    with db() as conn:
        listed = conn.execute("SELECT to_jsonb(l)::text FROM public.kyc_identity_match_cases_list() l").fetchall()
    assert listed and all(D not in row[0] for row in listed)


# ── no dead end: a decision covers the pair for that PAN under that key; a late creator page still opens a case ──

def _reviewer(verifier):  # noqa: F811
    reviewer, r_sid, r_auth = enrolled(verifier, "idm-dreviewer-" + __import__("uuid").uuid4().hex[:6])
    with fixture_db() as conn:
        conn.execute("UPDATE public.kyc_identity_matching_policy SET reviewer_user_id = %s", (reviewer,))
    return reviewer, r_sid, r_auth


def _again(app, uid: str, digest: str) -> str:
    """A re-verification of the user (a new approved PAN session), recorded under the test key."""
    from tests.kyc.test_kyc_pan_db import new_session
    sid = new_session(uid)
    assert approve(app, uid, sid, PAN) == "applied"
    return record(sid, digest)


def test_dead_end_a_reverifying_while_a_case_is_open_is_covered_by_its_decision(matching, verifier):  # noqa: F811
    a, sid_a = verified(matching, "idm-da")
    b, sid_b = verified(matching, "idm-db")
    record(sid_a, D)
    record(sid_b, D)
    assert _again(matching, b, D) == "recorded"  # (a1, b2): the same PAN again, no new evidence
    assert len(cases(a, b)) == 1
    assert _resolve(verifier, *_reviewer(verifier), _case_id(a, b), "different_people") == "resolved"
    assert verdict_for(a) == "none" and verdict_for(b) == "none"
    assert _again(matching, a, D) == "recorded" and len(cases(a, b)) == 1  # nor after the next year's


def test_dead_end_b_older_fingerprints_of_the_same_pan_are_covered_by_one_decision(matching, verifier):  # noqa: F811
    a, sid_a = verified(matching, "idm-dba")
    b, sid_b = verified(matching, "idm-dbb")
    record(sid_b, D)
    assert _again(matching, b, D) == "recorded"  # b holds b1 and b2, the same digest
    record(sid_a, D)
    assert len(cases(a, b)) == 1
    assert _resolve(verifier, *_reviewer(verifier), _case_id(a, b), "different_people") == "resolved"
    assert verdict_for(a) == "none" and verdict_for(b) == "none"
    # a different shared PAN, or a new key, is new evidence: a new case
    E = KEY.digest("ZZZZZ9999Z")
    assert _again(matching, a, E) == "recorded" and _again(matching, b, E) == "recorded"
    assert [x[2] for x in cases(a, b)] == ["different_people", None] and verdict_for(a) == "ambiguous"


def test_dead_end_c_a_creator_page_created_after_the_fingerprint_still_opens_the_case(matching):
    a, sid_a = verified(matching, "idm-dca")
    b, sid_b = verified(matching, "idm-dcb")
    with fixture_db() as conn:  # TEST-ONLY: a has no creator page of their own when the fingerprint is recorded
        pages = [r[0] for r in conn.execute("UPDATE public.streamers SET user_id = NULL WHERE user_id = %s "
                                            "RETURNING id", (a,)).fetchall()]
    record(sid_b, D)
    assert record(sid_a, D) == "recorded" and cases(a, b) == []
    with fixture_db() as conn:  # the creator page arrives later
        conn.execute("UPDATE public.streamers SET user_id = %s WHERE id = ANY(%s::uuid[])", (a, pages))
    assert verdict_for(a) == "ambiguous"
    with db() as conn, pytest.raises(REFUSED):  # owner only: F2 calls it, never the API
        conn.execute("SELECT public.kyc_identity_match_cases_open(%s)", (a,))
    with fixture_db() as conn:
        assert conn.execute("SELECT public.kyc_identity_match_cases_open(%s)", (a,)).fetchone()[0] == 1
        assert conn.execute("SELECT public.kyc_identity_match_cases_open(%s)", (a,)).fetchone()[0] == 0
    assert len(cases(a, b)) == 1 and record(sid_a, D) == "kept" and len(cases(a, b)) == 1


def test_dead_end_c_a_repeated_record_opens_the_late_case_too(matching):
    a, sid_a = verified(matching, "idm-dka")
    b, sid_b = verified(matching, "idm-dkb")
    with fixture_db() as conn:  # TEST-ONLY: as above
        pages = [r[0] for r in conn.execute("UPDATE public.streamers SET user_id = NULL WHERE user_id = %s "
                                            "RETURNING id", (a,)).fetchall()]
    record(sid_b, D)
    record(sid_a, D)
    with fixture_db() as conn:
        conn.execute("UPDATE public.streamers SET user_id = %s WHERE id = ANY(%s::uuid[])", (a, pages))
    assert record(sid_a, D) == "kept" and len(cases(a, b)) == 1
    assert record(sid_b, D) == "kept" and len(cases(a, b)) == 1
