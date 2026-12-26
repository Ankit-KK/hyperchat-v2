"""Payout path PR-A (migration 0090), SHADOW ONLY: the no-backdating guard on payout configuration, the batch walker,
batch close (a creator without a verified payout account is excluded and its instruction voided), dual-control approval
through step-up grants whose user is the actor (SEC-09), rejection and expiry voiding, and the recorded manifest."""

import hashlib
import json
import logging
import secrets
import uuid
from datetime import timedelta
from io import StringIO

import psycopg
import pytest

from app.core.logging import JsonFormatter
from app.payments.payouts import walk
from tests.integration import DOMAIN, fixture_db, make_streamer, make_user, requires_db, db
from tests.payments.safeguard_standin import PAYOUT, safeguards_present
from tests.payments.test_accounting_db import _paid
from tests.payments.test_ledger_db import LEDGER, ROLES, _paid_in, _post, _refund, as_role
from tests.payments.test_ledger_payout_db import (  # noqa: F401 (confirmed, drop_alerts: the fixtures)
    _adjust, _admin, _build, _export_event, _now, confirmed, drop_alerts)
from tests.payments.test_reversals_b_db import _evidence_at, _monitor_ran, _resolve_mismatches
from tests.stepup.test_mfa_api import ceremony, enroll
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.stepup.test_sec_a_f_db import GRANT, api, browser  # noqa: F401 (api: the fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
B = "/api/v1/admin/payouts/batches"
CLOSE = "SELECT o_result, o_batch_id FROM public.ledger_payout_batch_close(%s)"
APP_FNS = {"public.ledger_payout_batch_approve(bigint, text)", "public.ledger_payout_batch_reject(bigint, text)",
           "public.ledger_payout_manifest_build(bigint)", "public.ledger_payout_export_batch(bigint)"}
PREPARE = "SELECT o_expired, o_swept FROM public.ledger_payout_walk_prepare(%s)"
LEDGER_FNS = {"public.ledger_payout_walk_prepare(timestamp with time zone)",
              "public.ledger_payout_walk_candidates(timestamp with time zone)",
              "public.ledger_payout_batch_close(timestamp with time zone)"}
OWNER_FNS = {"public.ledger_payout_config_guard()", "public.ledger_payout_account_fingerprint(uuid)",
             "public.ledger_payout_batch_problem(bigint, text)", "public.ledger_payout_batch_payment_block(bigint)"}


@pytest.fixture(autouse=True)
def gate_open():
    """Every step reads W4's gate (0097): fresh monitor runs and no unresolved mismatch left by another suite."""
    _resolve_mismatches()
    _monitor_ran()


def _account(sid: str, status: str = "verified") -> None:
    """The creator's payout account in that verification status; a creator without an owner account gets one."""
    with fixture_db() as conn:
        uid, = conn.execute("SELECT user_id::text FROM public.streamers WHERE id = %s", (sid,)).fetchone()
    if uid is None:
        uid = make_user(f"payout-b-{secrets.token_hex(4)}{DOMAIN}")
        with fixture_db() as conn:
            conn.execute("UPDATE public.streamers SET user_id = %s WHERE id = %s", (uid, sid))
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.payout_accounts (user_id, streamer_id, account_holder_name, bank_name, "
                     "ifsc_code, account_number_encrypted, account_number_last4, account_type, "
                     "verification_status) SELECT %s, %s, 'Test Holder', 'Test Bank', 'TEST0000001', "
                     "'enc:v1:test', '4321', 'savings', %s WHERE NOT EXISTS (SELECT 1 FROM public.payout_accounts "
                     "WHERE streamer_id = %s)", (uid, sid, status, sid))


def _creator(account: str | None = "verified") -> tuple[str, str]:
    """An active creator with an owner account and, unless None, a payout account in that verification status."""
    uid = make_user(f"payout-b-{secrets.token_hex(4)}{DOMAIN}")
    sid = make_streamer(f"authtest-payb-{secrets.token_hex(4)}", user_id=uid)
    if account is not None:
        _account(sid, account)
    return sid, uid


def _earn(sid: str, amount: int = 100) -> None:
    did, _ = _paid(sid, amount)
    assert _post(did) == "recognized"


def _close(as_of) -> tuple:
    with as_role(LEDGER) as conn:
        return conn.execute(CLOSE, (as_of,)).fetchone()


def _prepare(as_of) -> tuple:
    with as_role(LEDGER) as conn:
        return conn.execute(PREPARE, (as_of,)).fetchone()


def _lines(batch: int) -> dict:
    with fixture_db() as conn:
        return {r[0]: r[1:] for r in conn.execute(
            "SELECT streamer_id::text, amount_inr_paise, excluded_reason, account_last4 FROM "
            "public.ledger_payout_batch_lines WHERE batch_id = %s", (batch,)).fetchall()}


def _voided(sid: str) -> int:
    with fixture_db() as conn:
        return conn.execute("SELECT count(*) FROM public.ledger_payout_instruction_voids v JOIN "
                            "public.ledger_payout_instructions p ON p.id = v.instruction_id WHERE p.streamer_id = %s",
                            (sid,)).fetchone()[0]


def _digest(batch: int) -> str:
    with fixture_db() as conn:
        return conn.execute("SELECT line_digest FROM public.ledger_payout_batches WHERE id = %s", (batch,)).fetchone()[0]


def record_approver(owner: str, expiry: str = "3 days") -> None:
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.ledger_payout_approval_policy (approver_user_id, batch_expiry, "
                     "effective_from, reason) VALUES (%s, %s::interval, clock_timestamp(), "
                     "'test: a payout approval policy')", (owner, expiry))


def forget_approvers() -> None:
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.ledger_payout_approval_policy DISABLE TRIGGER "
                     "ledger_payout_approval_policy_append_only")
        conn.execute("DELETE FROM public.ledger_payout_approval_policy WHERE reason = 'test: a payout approval policy'")
        conn.execute("ALTER TABLE public.ledger_payout_approval_policy ENABLE TRIGGER "
                     "ledger_payout_approval_policy_append_only")


@pytest.fixture
def policy():
    """Record the owner-only approver in force from now, as the schema owner does after deploy (each test inserts its
    own fixture owner: nothing is seeded); removed afterwards. The payout safeguards count as installed meanwhile."""
    with safeguards_present(PAYOUT):
        yield record_approver
    forget_approvers()


# ── grants and configuration ────────────────────────────────────────────────────

def test_grants_are_exact_and_the_policy_ships_empty():
    with fixture_db() as conn:
        for role in ROLES:
            for fn in APP_FNS | LEDGER_FNS | OWNER_FNS:
                held = conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, fn)).fetchone()[0]
                assert held == ((role == "hyperchat_app" and fn in APP_FNS)
                                or (role == LEDGER and fn in LEDGER_FNS)), (role, fn)
        assert conn.execute("SELECT count(*) FROM public.ledger_payout_approval_policy").fetchone()[0] == 0  # no seed


def test_only_the_schema_owner_writes_the_approver_and_the_row_is_append_only(policy):
    """Owner-only approver: no runtime role may write it (app and worker not even SELECT), and once written it is
    never updated, deleted or truncated (the 0029 evidence-guard style, through 0067's append-only trigger)."""
    t = "public.ledger_payout_approval_policy"
    with fixture_db() as conn:
        for role in ROLES:
            for priv in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                assert not conn.execute("SELECT has_table_privilege(%s, %s, %s)", (role, t, priv)).fetchone()[0], \
                    (role, priv)
        for role in ("hyperchat_app", "hyperchat_worker"):
            assert not conn.execute("SELECT has_table_privilege(%s, %s, 'SELECT')", (role, t)).fetchone()[0], role
    with db("hyperchat_app") as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(f"INSERT INTO {t} (approver_user_id, effective_from, reason) VALUES (gen_random_uuid(), "
                     "now(), 'test: a payout approval policy')")
    policy(_admin())
    for sql in (f"UPDATE {t} SET approver_user_id = gen_random_uuid()", f"DELETE FROM {t}", f"TRUNCATE {t}"):
        with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
            conn.execute(sql)


def test_payout_configuration_is_never_backdated():
    """W5 Skipped list: a rule, threshold or policy takes effect at or after now and after its newest row."""
    rule = ("INSERT INTO public.ledger_payout_rules (provider, payable, requires_funds_control, holdback_days, "
            "reserve_bp, reserve_days, effective_from, reason) VALUES ('stripe', false, true, 0, 0, 0, %s, "
            "'test: a backdated rule')")
    for sql, args in ((rule, ("-infinity",)), (rule, (_now() - timedelta(seconds=1),)),
                      ("INSERT INTO public.ledger_review_thresholds (threshold_inr_paise, effective_from, reason) "
                       "VALUES (1, now() - interval '1 day', 'test: a backdated threshold')", ()),
                      ("INSERT INTO public.ledger_payout_approval_policy (approver_user_id, effective_from, reason) "
                       "VALUES (gen_random_uuid(), now() - interval '1 day', 'test: a backdated policy')", ())):
        with fixture_db() as conn, pytest.raises(psycopg.errors.InvalidParameterValue):
            conn.execute(sql, args)


# ── walker and close ────────────────────────────────────────────────────────────

def test_close_excludes_a_creator_without_a_verified_account_and_keeps_the_amount_owed():
    paid, missing, pending = _creator(), _creator(None), _creator("pending")
    for sid, _ in (paid, missing, pending):
        _earn(sid)
    as_of = _now()
    for sid, _ in (paid, missing, pending):
        assert _build(sid, as_of)[0] == "instructed"
    result, batch = _close(as_of)
    assert result == "closed"
    assert _lines(batch) == {paid[0]: (8900, None, "4321"), missing[0]: (8900, "account_missing", None),
                             pending[0]: (8900, "account_unverified", "4321")}
    assert (_voided(paid[0]), _voided(missing[0]), _voided(pending[0])) == (0, 1, 1)
    assert _close(as_of) == ("not_after_latest", None)  # periods only move forward
    assert _build(paid[0]) == ("earlier_payout_open", None)  # its batch is still open
    _export_event(batch)
    later = _now()  # the excluded amount was voided, so it is owed again; the included one counts as instructed
    assert _build(missing[0], later)[0] == "instructed" and _build(paid[0], later)[0] == "nothing_payable"


def test_the_walker_evaluates_each_creator_and_closes_the_period():
    sid, _ = _creator()
    _earn(sid)
    as_of, out = _now(), StringIO()
    with as_role(LEDGER) as conn:
        assert walk(conn, as_of, out) == 0
    assert "prepared: " in out.getvalue() and "batch: closed" in out.getvalue()
    with fixture_db() as conn:
        batch = conn.execute("SELECT id FROM public.ledger_payout_batches WHERE as_of = %s", (as_of,)).fetchone()[0]
    assert _lines(batch)[sid] == (8900, None, "4321")
    with as_role(LEDGER) as conn:  # a re-run of the same period evaluates nobody and closes nothing new
        assert walk(conn, as_of, StringIO()) == 2


def test_an_open_batch_older_than_its_window_expires_and_voids_its_instructions():
    sid, _ = _creator()
    _earn(sid)
    as_of = _now()
    _build(sid, as_of)
    _, batch = _close(as_of)
    with fixture_db() as conn, conn.transaction():  # age it (test only: the table is append-only for every role)
        conn.execute("ALTER TABLE public.ledger_payout_batches DISABLE TRIGGER ledger_payout_batches_append_only")
        conn.execute("UPDATE public.ledger_payout_batches SET built_at = now() - interval '4 days' WHERE id = %s",
                     (batch,))
        conn.execute("ALTER TABLE public.ledger_payout_batches ENABLE TRIGGER ledger_payout_batches_append_only")
    expired, _ = _prepare(_now())  # the walker's first step, before any build
    assert expired >= 1
    with fixture_db() as conn:
        assert conn.execute("SELECT event FROM public.ledger_payout_batch_events WHERE batch_id = %s",
                            (batch,)).fetchone()[0] == "expired"
    assert _voided(sid) == 1 and _build(sid)[0] == "instructed"  # owed again, never deducted as paid


def test_the_policy_sets_the_approval_window_within_its_cap(policy):
    """Q6 (owner ruling): 3 days; the approver row may shorten it, never lengthen it (that is a new migration)."""
    for too in ("3 days 1 second", "0", "-1 hour"):
        with pytest.raises(psycopg.errors.CheckViolation):
            policy(_admin(), too)
    sid, _ = _creator()
    batch = _batch(sid)
    with fixture_db() as conn, conn.transaction():  # two hours old: inside the default window
        conn.execute("ALTER TABLE public.ledger_payout_batches DISABLE TRIGGER ledger_payout_batches_append_only")
        conn.execute("UPDATE public.ledger_payout_batches SET built_at = now() - interval '2 hours' WHERE id = %s",
                     (batch,))
        conn.execute("ALTER TABLE public.ledger_payout_batches ENABLE TRIGGER ledger_payout_batches_append_only")
    _prepare(_now())
    assert _voided(sid) == 0
    policy(_admin(), "1 hour")
    assert _prepare(_now())[0] >= 1 and _voided(sid) == 1


def test_prepare_voids_an_unbatched_instruction_of_an_earlier_period():
    """A build whose period never closed (the walk stopped) must not keep the amount deducted forever."""
    sid, _ = _creator()
    _earn(sid)
    stale = _now()
    assert _build(sid, stale)[0] == "instructed"
    assert _prepare(stale)[1] == 0  # the same period is not stale
    later = _now()
    assert _prepare(later)[1] >= 1 and _voided(sid) == 1
    assert _build(sid, later)[0] == "instructed"  # owed again in the new period


def test_close_pays_a_creator_without_their_foreign_earnings_until_the_final_rate_l_fx_1():
    """L-FX-1 since 0122: the figures withhold the foreign donation itself; the creator's other money is paid."""
    sid, _ = _creator()
    did, _ = _paid_in(sid, "1.00", "89.07", "USD")
    assert _post(did) == "recognized"
    assert _build(sid, _now())[0] == "nothing_payable"  # never an unevidenced rupee figure
    _earn(sid)
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    _, batch = _close(as_of)
    assert _lines(batch)[sid][:2] == (8900, None) and _voided(sid) == 0


# ── approval, rejection, manifest (through the API, with real passkey grants) ──

def _admin_session(api, local: str):  # noqa: F811
    """An administrator with a passkey: (browser, headers, authenticator, user id)."""
    email = f"{local}-{secrets.token_hex(3)}{DOMAIN}"
    uid = make_user(email, role="admin")
    b, h = browser(api, email)
    return b, h, enroll(api, b, h, email), uid


def _batch(sid: str) -> int:
    _earn(sid)
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    result, batch = _close(as_of)
    assert result == "closed"
    return batch


def _post_with(b, h, auth, action: str, batch: int, params: dict, path: str, body: dict | None):
    grant = ceremony(b, h, auth, action, f"payout-batch:{batch}", params)["grant_id"]
    return b.post(f"{B}/{batch}/{path}", json=body, headers={**h, GRANT: grant})


def _approve(b, h, auth, batch: int, digest: str):
    return _post_with(b, h, auth, "payout.batch.approve", batch, {"digest": digest}, "approve", {"digest": digest})


def _events(batch: int) -> int:
    with fixture_db() as conn:
        return conn.execute("SELECT count(*) FROM public.ledger_payout_batch_events WHERE batch_id = %s",
                            (batch,)).fetchone()[0]


def test_only_the_recorded_owner_approves_and_the_manifest_is_recorded(api, policy):  # noqa: F811
    sid, _ = _creator()
    batch = _batch(sid)
    digest = _digest(batch)
    a, ha, auth_a, owner = _admin_session(api, "payb-a")
    b, hb, auth_b, _ = _admin_session(api, "payb-b")

    r = a.post(f"{B}/{batch}/approve", json={"digest": digest}, headers=ha)  # no grant, even in draft
    assert r.status_code == 403 and r.json()["reason"] == "step_up_required", r.text
    r = _approve(a, ha, auth_a, batch, digest)
    assert r.status_code == 409 and r.json()["code"] == "owner_unset", r.text  # nothing seeded: nobody approves

    policy(owner)
    r = _approve(b, hb, auth_b, batch, digest)  # another administrator, with a valid grant of their own
    assert r.status_code == 403 and r.json()["code"] == "not_owner", r.text
    assert _events(batch) == 0  # the refusal rolled back: no event, the grant is unspent
    assert _approve(a, ha, auth_a, batch, "0" * 64).json()["code"] == "digest_mismatch"
    assert _post_with(a, ha, auth_a, "payout.manifest.export", batch, {}, "manifest", None).json()["code"] == \
        "not_approved"
    r = _approve(a, ha, auth_a, batch, digest)
    assert r.status_code == 200 and (r.json()["result"], r.json()["approvals"]) == ("approved", 1), r.text
    r = _approve(a, ha, auth_a, batch, digest)
    assert r.status_code == 409 and r.json()["code"] == "already_approved", r.text

    r = _post_with(b, hb, auth_b, "payout.manifest.export", batch, {}, "manifest", None)
    assert r.status_code == 200, r.text
    sha = r.json()["sha256"]
    file = a.get(f"{B}/{batch}/manifest", headers=ha)
    assert file.status_code == 200 and hashlib.sha256(file.content).hexdigest() == sha == \
        file.headers["x-manifest-sha256"]
    text = file.content.decode()
    first, header, row = text.split("\n")[:3]
    assert first.startswith("# HYPERCHAT SHADOW MANIFEST - NOT A PAYMENT INSTRUCTION")
    assert header.split(",")[4:7] == ["beneficiary_id", "amount_inr_paise", "currency"]
    assert row.split(",")[4:9] == [sid, "8900", "INR", row.split(",")[7], "4321"]
    assert "Test Holder" not in text and "TEST0000001" not in text and "enc:" not in text  # no bank details
    with fixture_db() as conn:  # every actor is the grant's user, never a client-supplied id (SEC-09)
        rows = conn.execute("SELECT e.actor_user_id = g.user_id FROM public.ledger_payout_batch_events e JOIN "
                            "public.stepup_grants g ON g.id = e.grant_id WHERE e.batch_id = %s", (batch,)).fetchall()
    assert rows and all(r[0] for r in rows)
    assert _post_with(a, ha, auth_a, "payout.manifest.export", batch, {}, "manifest", None).json()["code"] == \
        "not_open"  # one manifest per batch


@pytest.mark.parametrize("state", ["disabled", "demoted", "deleted"])
def test_an_inactive_owner_account_approves_nothing(policy, state):
    """Fail closed: the named account must exist, be active and an administrator at approval and export (checked
    before the grant is claimed, so the definer answers it to any caller)."""
    sid, _ = _creator()
    batch = _batch(sid)
    owner = make_user(f"payb-owner-{secrets.token_hex(4)}{DOMAIN}", role="admin")
    if state == "deleted":  # no FK: the row keeps naming an account that no longer exists
        owner = str(uuid.uuid4())
    else:
        with fixture_db() as conn:
            conn.execute("UPDATE public.users SET " + ("is_active = false" if state == "disabled" else "role = 'user'")
                         + " WHERE id = %s", (owner,))
    policy(owner)
    with db("hyperchat_app") as conn:
        assert conn.execute("SELECT o_result FROM public.ledger_payout_batch_approve(%s, %s)",
                            (batch, _digest(batch))).fetchone()[0] == "owner_inactive"
        assert conn.execute("SELECT o_result FROM public.ledger_payout_manifest_build(%s)",
                            (batch,)).fetchone()[0] == "owner_inactive"
    assert _events(batch) == 0


def test_the_manifest_needs_the_approval_of_the_owner_recorded_now(api, policy):  # noqa: F811
    """An approval by a previous owner account does not authorize export after the owner records another."""
    sid, _ = _creator()
    batch = _batch(sid)
    digest = _digest(batch)
    a, ha, auth_a, owner = _admin_session(api, "payb-m")
    policy(owner)
    assert _approve(a, ha, auth_a, batch, digest).json()["result"] == "approved"
    policy(_admin())
    assert _post_with(a, ha, auth_a, "payout.manifest.export", batch, {}, "manifest", None).json()["code"] == \
        "not_approved"


def test_rejection_voids_the_batch_and_a_changed_account_refuses_approval(api, policy):  # noqa: F811
    sid, uid = _creator()
    batch = _batch(sid)
    a, ha, auth_a, owner = _admin_session(api, "payb-r")
    policy(owner)
    with fixture_db() as conn:  # an edit between the build and the approval
        conn.execute("UPDATE public.payout_accounts SET upi_id = 'changed@test', updated_at = now() "
                     "WHERE user_id = %s", (uid,))
    r = _approve(a, ha, auth_a, batch, _digest(batch))
    assert r.status_code == 409 and r.json()["code"] == "account_changed", r.text
    reason = "account changed after the build"
    r = _post_with(a, ha, auth_a, "payout.batch.reject", batch, {"reason": reason}, "reject", {"reason": reason})
    assert r.status_code == 200 and r.json()["voided"] == 1, r.text
    assert _voided(sid) == 1 and _build(sid)[0] == "instructed"  # owed again


def test_a_refund_after_the_build_refuses_approval(api, policy, drop_alerts):  # noqa: F811
    """The live re-check: an unmirrored reversal is a block now; once mirrored, the balance fell below the batch."""
    sid, _ = _creator()
    did, pid = _paid(sid, 100)
    assert _post(did) == "recognized"
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    _, batch = _close(as_of)
    a, ha, auth_a, owner = _admin_session(api, "payb-f")
    policy(owner)
    digest = _digest(batch)
    _refund(did, pid, 10000, [])
    r = _approve(a, ha, auth_a, batch, digest)
    assert r.status_code == 409 and r.json()["code"] == "blocks_present", r.text  # ledger_behind
    assert _post(did) == "reversed"
    r = _approve(a, ha, auth_a, batch, digest)
    assert r.status_code == 409 and r.json()["code"] == "balance_changed", r.text


def test_the_definers_refuse_without_a_grant_whatever_the_caller(policy):
    policy(_admin())
    sid, _ = _creator()
    batch = _batch(sid)
    with db("hyperchat_app") as conn:  # draft enforcement, no grant: the legacy path is refused for money
        assert conn.execute("SELECT o_result FROM public.ledger_payout_batch_approve(%s, %s)",
                            (batch, _digest(batch))).fetchone()[0] == "step_up_required"
        assert conn.execute("SELECT o_result FROM public.ledger_payout_manifest_build(%s)",
                            (batch,)).fetchone()[0] == "not_approved"
        assert conn.execute("SELECT o_result FROM public.ledger_payout_batch_reject(%s, %s)",
                            (batch, "a long enough reason")).fetchone()[0] == "step_up_required"


def test_a_waiver_is_capped_below_the_agency_commission(portal):  # noqa: F811
    """W5 Skipped list (L-AGENCY-1): with a commission accrued, the waiver cap is the platform share minus it."""
    from datetime import UTC, datetime
    from tests.agency.test_agency_commission_accrual_db import accrue, recognized, seed_rate
    from tests.agency.test_agency_commission_rates_db import affiliation
    aff, sid = affiliation(portal, 'payb-waiver')
    seed_rate(aff, 500, datetime.now(UTC) - timedelta(days=1))  # 5 %: INR 5 of an INR 100 donation
    did, _ = recognized(sid, '100')
    assert accrue(did) == 'on_hold'  # held until G7, but the commission entry is in the ledger
    admin = _admin()  # platform 1100 paise, commission 500: HyperChat keeps 600 to waive
    assert _adjust(sid, 'fee_waiver', 601, admin)[0] == 'above_platform_share'
    assert _adjust(sid, 'fee_waiver', 600, admin)[0] == 'recorded'


# ── payout export (migration 0097): EXPORT ONLY, nothing is paid ──

def _manifested(api, policy, tag: str):  # noqa: F811
    """A creator with one payable line in a batch the recorded owner approved and manifested."""
    sid, uid = _creator()
    batch = _batch(sid)
    a, ha, auth, owner = _admin_session(api, tag)
    policy(owner)
    assert _approve(a, ha, auth, batch, _digest(batch)).json()["result"] == "approved"
    assert _post_with(a, ha, auth, "payout.manifest.export", batch, {}, "manifest", None).status_code == 200
    return a, ha, auth, sid, uid, batch


def _export(a, ha, auth, batch: int):
    return _post_with(a, ha, auth, "payout.batch.export", batch, {}, "export", None)


def _age_event(batch: int, event: str, interval: str) -> None:
    """Test only: the events table is append-only for every role, so age one event with its guard off."""
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.ledger_payout_batch_events DISABLE TRIGGER "
                     "ledger_payout_batch_events_append_only")
        conn.execute("UPDATE public.ledger_payout_batch_events SET recorded_at = now() - %s::interval "
                     "WHERE batch_id = %s AND event = %s", (interval, batch, event))
        conn.execute("ALTER TABLE public.ledger_payout_batch_events ENABLE TRIGGER "
                     "ledger_payout_batch_events_append_only")


def test_the_export_is_checksummed_chained_and_re_delivered_as_the_identical_bytes(api, policy, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, "hyperchat.security")
    a, ha, auth, sid, _, batch = _manifested(api, policy, "payb-x1")
    r = a.post(f"{B}/{batch}/export", headers=ha)  # no grant, even in draft
    assert r.status_code == 403 and r.json()["reason"] == "step_up_required", r.text
    first = _export(a, ha, auth, batch)
    assert first.status_code == 200, first.text
    sha = hashlib.sha256(first.content).hexdigest()
    assert first.headers["x-export-sha256"] == sha and first.headers["x-export-delivery"] == "1"
    assert first.headers["x-export-result"] == "exported" and first.headers["cache-control"] == "no-store"
    text = first.content.decode()
    banner, chain, header, row = text.split("\n")[:4]
    assert banner == "# HYPERCHAT PAYOUT EXPORT - NOT EXECUTED - NO PAYMENT HAS BEEN MADE - format=export-1"
    assert header.split(",")[:2] == ["export_batch_id", "payout_reference"]
    assert row.split(",")[4:9] == [sid, "8900", "INR", row.split(",")[7], "4321"]
    assert "Test Holder" not in text and "TEST0000001" not in text and "enc:" not in text  # no bank details
    with fixture_db() as conn:
        manifest_sha = conn.execute("SELECT sha256 FROM public.ledger_payout_manifests WHERE batch_id = %s",
                                    (batch,)).fetchone()[0]
        stored = conn.execute("SELECT sha256, manifest_sha256, row_count, total_inr_paise FROM "
                              "public.ledger_payout_exports WHERE batch_id = %s", (batch,)).fetchone()
    assert chain == f"# batch={batch} manifest_sha256={manifest_sha}" and stored == (sha, manifest_sha, 1, 8900)
    again = _export(a, ha, auth, batch)  # a fresh grant: the identical stored bytes, never a rebuild
    assert again.status_code == 200 and again.content == first.content, again.text
    assert again.headers["x-export-delivery"] == "2" and again.headers["x-export-result"] == "redelivered"
    lines = [json.loads(JsonFormatter().format(r)) for r in caplog.records
             if r.getMessage() == "payout_export_delivered"]
    assert [(e["batch_id"], e["sha256"], e["result"], e["delivery"]) for e in lines] == [  # docs/backup-recovery.md
        (batch, sha, "exported", 1), (batch, sha, "redelivered", 2)]
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.ledger_payout_exports WHERE batch_id = %s",
                            (batch,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM public.ledger_payout_batch_events WHERE batch_id = %s AND "
                            "event = 'exported'", (batch,)).fetchone()[0] == 1
        assert conn.execute("SELECT array_agg(sha256 ORDER BY delivery_no), count(DISTINCT actor_user_id) FROM "
                            "public.ledger_payout_export_deliveries WHERE batch_id = %s", (batch,)).fetchone() == \
            ([sha, sha], 1)
    assert a.get(f"{B}/{batch}/export", headers=ha).status_code in (404, 405)  # no GET returns the bytes


def test_the_export_needs_a_manifest_and_the_recorded_owner(api, policy):  # noqa: F811
    sid, _ = _creator()
    batch = _batch(sid)
    a, ha, auth_a, owner = _admin_session(api, "payb-x2")
    b, hb, auth_b, _ = _admin_session(api, "payb-x3")
    assert _export(a, ha, auth_a, batch).json()["code"] == "owner_unset"  # nothing seeded: nobody exports
    policy(owner)
    assert _export(a, ha, auth_a, batch).json()["code"] == "not_manifested"
    assert _approve(a, ha, auth_a, batch, _digest(batch)).json()["result"] == "approved"
    assert _export(a, ha, auth_a, batch).json()["code"] == "not_manifested"  # approved is not enough
    assert _post_with(a, ha, auth_a, "payout.manifest.export", batch, {}, "manifest", None).status_code == 200
    r = _export(b, hb, auth_b, batch)  # another administrator with a valid grant of their own
    assert r.status_code == 403 and r.json()["code"] == "not_owner", r.text
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.ledger_payout_exports WHERE batch_id = %s",
                            (batch,)).fetchone()[0] == 0  # the refusal rolled back
    assert _export(a, ha, auth_a, batch).status_code == 200


def test_the_export_repeats_the_live_recheck_and_refuses_an_owner_who_is_gone(api, policy):  # noqa: F811
    a, ha, auth, sid, uid, batch = _manifested(api, policy, "payb-x4")
    with fixture_db() as conn:  # an account edit between the manifest and the export
        conn.execute("UPDATE public.payout_accounts SET upi_id = 'changed@test', updated_at = now() "
                     "WHERE user_id = %s", (uid,))
    r = _export(a, ha, auth, batch)
    assert r.status_code == 409 and r.json()["code"] == "account_changed", r.text
    with db("hyperchat_app") as conn:  # the owner account disabled: fail closed, to any caller
        with fixture_db() as owner_conn:
            owner_conn.execute("UPDATE public.users SET is_active = false WHERE id = (SELECT approver_user_id FROM "
                               "public.ledger_payout_approval_policy ORDER BY effective_from DESC LIMIT 1)")
        assert conn.execute("SELECT o_result FROM public.ledger_payout_export_batch(%s)",
                            (batch,)).fetchone()[0] == "owner_inactive"


def test_a_manifested_batch_can_be_rejected_but_an_exported_one_cannot(api, policy):  # noqa: F811
    a, ha, auth, sid, _, batch = _manifested(api, policy, "payb-x5")
    reason = "rejected before it was exported"
    r = _post_with(a, ha, auth, "payout.batch.reject", batch, {"reason": reason}, "reject", {"reason": reason})
    assert r.status_code == 200 and r.json()["voided"] == 1, r.text  # nothing left the system: owed again
    assert _export(a, ha, auth, batch).json()["code"] == "not_open"
    a2, ha2, auth2, sid2, _, batch2 = _manifested(api, policy, "payb-x6")
    assert _export(a2, ha2, auth2, batch2).status_code == 200
    r = _post_with(a2, ha2, auth2, "payout.batch.reject", batch2, {"reason": reason}, "reject", {"reason": reason})
    assert r.status_code == 409 and r.json()["code"] == "not_open", r.text
    assert _voided(sid2) == 0  # the exported amount stays deducted: there is no abandon path in this PR


@pytest.mark.parametrize("closed_as", ["manifested", "rejected", "expired", "exported"])
def test_the_list_and_the_detail_answer_one_closed_as_for_a_manifested_batch(api, policy, closed_as):  # noqa: F811
    """Since 0097 a manifested batch can also be rejected, expired or exported: the terminal event is the answer."""
    a, ha, auth, _, _, batch = _manifested(api, policy, f"payb-c-{closed_as}")
    if closed_as == "rejected":
        reason = "rejected after its manifest"
        assert _post_with(a, ha, auth, "payout.batch.reject", batch, {"reason": reason}, "reject",
                          {"reason": reason}).status_code == 200
    elif closed_as == "expired":
        _age_event(batch, "manifested", "4 days")
        assert _prepare(_now())[0] >= 1
    elif closed_as == "exported":
        assert _export(a, ha, auth, batch).status_code == 200
    detail, listed = a.get(f"{B}/{batch}", headers=ha), a.get(B, headers=ha)
    assert (detail.status_code, listed.status_code) == (200, 200), (detail.text, listed.text)
    assert [e["event"] for e in detail.json()["events"]] == \
        ["approved", "manifested"] + ([] if closed_as == "manifested" else [closed_as])
    row = next(b for b in listed.json()["batches"] if b["id"] == batch)
    assert row == detail.json()["batch"] and (row["closed_as"], row["approvals"]) == (closed_as, 1)


def test_a_manifested_batch_expires_a_window_after_its_manifest_not_after_its_build(api, policy):  # noqa: F811
    a, ha, auth, sid, _, batch = _manifested(api, policy, "payb-x7")
    with fixture_db() as conn, conn.transaction():  # built long ago, manifested just now
        conn.execute("ALTER TABLE public.ledger_payout_batches DISABLE TRIGGER ledger_payout_batches_append_only")
        conn.execute("UPDATE public.ledger_payout_batches SET built_at = now() - interval '10 days' WHERE id = %s",
                     (batch,))
        conn.execute("ALTER TABLE public.ledger_payout_batches ENABLE TRIGGER ledger_payout_batches_append_only")
    _prepare(_now())
    assert _voided(sid) == 0 and _events(batch) == 2  # approved + manifested: the window runs from the manifest
    _age_event(batch, "manifested", "4 days")
    assert _prepare(_now())[0] >= 1 and _voided(sid) == 1  # past it: expired, owed again, not deducted forever
    assert _export(a, ha, auth, batch).json()["code"] == "not_open"


def _written(batch: int) -> tuple:
    with fixture_db() as conn:
        return conn.execute(
            "SELECT (SELECT count(*) FROM public.ledger_payout_batch_events WHERE batch_id = %(b)s), "
            "(SELECT count(*) FROM public.ledger_payout_manifests WHERE batch_id = %(b)s), "
            "(SELECT count(*) FROM public.ledger_payout_exports WHERE batch_id = %(b)s), "
            "(SELECT count(*) FROM public.ledger_payout_export_deliveries WHERE batch_id = %(b)s)",
            {"b": batch}).fetchone()


@pytest.mark.parametrize("stage", ["approve", "manifest", "export", "redeliver"])
def test_a_closed_gate_or_a_w4_block_refuses_every_step_and_writes_nothing(api, policy, stage):  # noqa: F811
    sid, _ = _creator()
    batch = _batch(sid)
    a, ha, auth, owner = _admin_session(api, f"payb-k-{stage}")
    policy(owner)
    steps = {"approve": lambda: _approve(a, ha, auth, batch, _digest(batch)),
             "manifest": lambda: _post_with(a, ha, auth, "payout.manifest.export", batch, {}, "manifest", None),
             "export": lambda: _export(a, ha, auth, batch),
             "redeliver": lambda: _export(a, ha, auth, batch)}
    for name, step in steps.items():  # no block: every earlier step is allowed
        if name == stage:
            break
        assert step().status_code == 200, name
    before = _written(batch)

    def refused(code: str) -> None:
        r = steps[stage]()
        assert r.status_code == 409 and r.json()["code"] == code, r.text
        assert _written(batch) == before

    _monitor_ran(ok=False)
    refused("payout_gate_closed")
    _monitor_ran()
    assert steps[stage]().status_code == 200  # the gate is open again and nothing is blocked: allowed
    before = _written(batch)
    did, pid = _paid(sid, 100)  # a later payment, not in the ledger: no balance or ledger check can see its dispute
    _evidence_at(did, pid, "dispute", f"disp_{secrets.token_hex(6)}", "open", 0)
    if stage in ("approve", "manifest"):
        return  # the step is done once per batch: the block case needs its own batch (next test)
    refused("payout_block")


@pytest.mark.parametrize("stage", ["approve", "manifest", "export"])
def test_a_w4_block_refuses_approval_manifest_and_first_export(api, policy, stage):  # noqa: F811
    sid, _ = _creator()
    batch = _batch(sid)
    a, ha, auth, owner = _admin_session(api, f"payb-w-{stage}")
    policy(owner)
    if stage != "approve":
        assert _approve(a, ha, auth, batch, _digest(batch)).status_code == 200
    if stage == "export":
        assert _post_with(a, ha, auth, "payout.manifest.export", batch, {}, "manifest", None).status_code == 200
    before = _written(batch)
    did, pid = _paid(sid, 100)
    _evidence_at(did, pid, "dispute", f"disp_{secrets.token_hex(6)}", "open", 0)
    r = {"approve": lambda: _approve(a, ha, auth, batch, _digest(batch)),
         "manifest": lambda: _post_with(a, ha, auth, "payout.manifest.export", batch, {}, "manifest", None),
         "export": lambda: _export(a, ha, auth, batch)}[stage]()
    assert r.status_code == 409 and r.json()["code"] == "payout_block", r.text
    assert _written(batch) == before


def test_the_batch_check_has_one_overload_and_answers_per_purpose(policy):
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND "
                            "proname = 'ledger_payout_batch_problem'").fetchone()[0] == 1
    sid, _ = _creator()
    batch = _batch(sid)
    owner = _admin()
    policy(owner)
    with fixture_db() as conn:
        def ask(b, purpose):
            return conn.execute("SELECT public.ledger_payout_batch_problem(%s, %s)", (b, purpose)).fetchone()[0]
        assert (ask(batch, "approve"), ask(batch, "manifest")) == (None, None)  # as before
        assert ask(batch, "export") == "not_manifested" and ask(batch, "bogus") == "bad_request"
        assert ask(-1, "approve") == "not_found"


def test_a_batch_whose_every_line_is_excluded_has_nothing_to_pay(policy):
    sid, _ = _creator(None)  # no payout account
    _earn(sid)
    as_of = _now()
    assert _build(sid, as_of)[0] == "instructed"
    _, batch = _close(as_of)
    policy(_admin())
    assert _lines(batch)[sid][1] == "account_missing"
    with fixture_db() as conn:
        assert conn.execute("SELECT public.ledger_payout_batch_problem(%s, 'approve')",
                            (batch,)).fetchone()[0] == "nothing_to_pay"


def test_nothing_in_the_payout_path_can_pay_or_execute():
    """EXPORT ONLY: no paid, executed or settled state, name, route or outbound client exists."""
    import re
    from pathlib import Path
    from app.payments.payouts_routes import admin_payouts_router
    words = r"(^|_)(paid|executed|execution|settled|settlement|disburse|disbursed|disbursement)(_|$)"
    with fixture_db() as conn:
        names = conn.execute(
            "SELECT n FROM (SELECT relname AS n FROM pg_class WHERE relnamespace = 'public'::regnamespace AND "
            "relname LIKE 'ledger_payout%%' UNION SELECT a.attname FROM pg_attribute a JOIN pg_class c ON "
            "c.oid = a.attrelid WHERE c.relnamespace = 'public'::regnamespace AND c.relname LIKE 'ledger_payout%%' "
            "AND a.attnum > 0 AND NOT a.attisdropped UNION SELECT proname FROM pg_proc WHERE pronamespace = "
            "'public'::regnamespace AND proname LIKE 'ledger_payout%%') x WHERE n ~* %s", (words,)).fetchall()
        assert names == []
        events = conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = "
                              "'ledger_payout_batch_events_event_check'").fetchone()[0]
        assert sorted(re.findall(r"'(\w+)'", events)) == ["approved", "expired", "exported", "manifested", "rejected"]
        states = [d for (d,) in conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = "
                                             "'public.ledger_payout_instructions'::regclass AND contype = 'c'")
                  if "state" in d]
        assert states and all(re.findall(r"'(\w+)'", d) == ["draft"] for d in states)  # 0075's CHECK is untouched
        for role in ROLES:  # no runtime role writes the export tables; the app cannot even read the body
            for t in ("ledger_payout_exports", "ledger_payout_export_deliveries"):
                for priv in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                    assert not conn.execute("SELECT has_table_privilege(%s, %s, %s)", (role, f"public.{t}", priv)
                                            ).fetchone()[0], (role, t, priv)
            assert conn.execute("SELECT has_table_privilege(%s, 'public.ledger_payout_exports', 'SELECT')",
                                (role,)).fetchone()[0] is (role == "hyperchat_readonly"), role
        assert conn.execute("SELECT has_table_privilege('hyperchat_app', 'public.ledger_payout_export_deliveries', "
                            "'SELECT')").fetchone()[0] is True
    assert not [r.path for r in admin_payouts_router.routes
                if re.search(r"paid|execut|settle|disburs|send|transfer", r.path, re.I)]
    root = Path(__file__).resolve().parents[2] / "app" / "payments"
    for name in ("payouts.py", "payouts_routes.py"):  # no client that could reach a bank or a provider
        text = (root / name).read_text(encoding="utf-8")
        assert not re.search(r"^\s*(import|from)\s+(httpx|requests|urllib|aiohttp|boto3|stripe|razorpay)\b", text, re.M)
