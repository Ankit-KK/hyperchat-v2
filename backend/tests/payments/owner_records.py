"""What the recorded owner records with a passkey (migration 0150): a creator's reserve, an adjustment, and the confirmation
after a restore. Each call approves exactly its values, as the routes do, and writes only when the answer is `recorded`."""

import hashlib
import secrets
from contextlib import contextmanager

import psycopg

from tests.integration import db, fixture_db
from tests.stepup.test_stepup_db import approver, grant, guards_off, spend

RESERVE_ACTION, ADJUST_ACTION, CONFIRM_ACTION = ("ledger.creator.reserve", "ledger.creator.adjustment",
                                                 "ledger.payout.restore_confirm")
NOTES = ("ledger_reinstatement_marks", "ledger_reinstatement_notes")  # the second names the first
TABLES = ("ledger_creator_reserve_events", "ledger_adjustments", "ledger_payout_restore_confirmations")
POLICY = "ledger_payout_approval_policy"


@contextmanager
def recorded_owner(uid: str):
    """TEST-ONLY: this account is the recorded owner meanwhile. The table's guards are off for the one row, so this also
    works where a test already counts the payout safeguards as installed."""
    with guards_off(POLICY) as conn:
        row, = conn.execute(f"INSERT INTO public.{POLICY} (approver_user_id, effective_from, reason) VALUES "
                            "(%s, clock_timestamp(), 'test: the owner of one record') RETURNING id", (uid,)).fetchone()
    try:
        yield
    finally:
        with guards_off(POLICY) as conn:
            conn.execute(f"DELETE FROM public.{POLICY} WHERE id = %s", (row,))


def forget_records() -> None:
    """TEST-ONLY: these tables as after the installation. Another test's clean-up may have taken out single rows, and
    then the numbering has a gap, as it should."""
    for table in (*reversed(NOTES), *reversed(TABLES)):
        with guards_off(table) as conn:
            conn.execute(f"DELETE FROM public.{table}")


def evidence() -> dict:
    """A reference and a file that no other record has."""
    ref = "ticket-" + secrets.token_hex(6)
    return {"evidence_ref": ref, "evidence_sha256": hashlib.sha256(ref.encode()).hexdigest()}


def call(function: str, args: tuple, conn=None) -> dict:
    """The definer without a passkey."""
    sql = f"SELECT public.{function}({', '.join(['%s'] * len(args))})"
    if conn is not None:
        return conn.execute(sql, args).fetchone()[0]
    with db() as own, own.transaction():
        return own.execute(sql, args).fetchone()[0]


def _approver(uid: str) -> tuple:
    verifier, session, authenticator = approver(uid)
    return verifier, uid, session, authenticator


def _record(uid: str, action: str, target: str, params: dict, function: str, args: tuple, *, signed=None,
            approved=None, before=None, after=None) -> dict:
    """`signed`: values the passkey approved instead of the ones sent. `approved`: called when the approval exists and nothing
    is open yet. `before` / `after`: called with the open transaction, ahead of the definer and ahead of the commit."""
    with fixture_db() as conn:  # one test records more than the ten approvals an administrator has in ten minutes
        conn.execute("DELETE FROM public.stepup_rate_limits WHERE key = 'user:' || %s", (uid,))
    given = grant(*_approver(uid), {"action": action, "target": target, "params": {**params, **(signed or {})}})
    if approved:
        approved()
    with db() as conn:
        with conn.transaction() as tx:
            assert spend(conn, uid, given) == "ok"
            if before:
                before(conn)
            result = call(function, args, conn)
            if after:
                after(conn)
            if result["result"] != "recorded":
                raise psycopg.Rollback(tx)  # as the routes: the approval stays unused
    return result


def reserve_values(**kw) -> dict:
    values = {"kind": "rate", "step": "imposed", "previous": None, "amount_inr_paise": None, "rate_bp": 2500,
              "reason": "test: the internal reason", "creator_text": "test: what the creator reads",
              "release_condition": "test: when it ends", "review_on": "2099-01-31", **evidence(), "recorded_at": None}
    if kw.get("step") == "released":
        values |= dict.fromkeys(("amount_inr_paise", "rate_bp", "creator_text", "release_condition", "review_on"))
    return values | kw


def reserve_args(sid: str, v: dict) -> tuple:
    return (sid, *(v[k] for k in ("kind", "step", "previous", "amount_inr_paise", "rate_bp", "reason", "creator_text",
                                  "release_condition", "review_on", "evidence_ref", "evidence_sha256", "recorded_at")))


def reserve(uid: str, sid: str, *, target=None, signed=None, approved=None, before=None, after=None, **kw) -> dict:
    v = reserve_values(**kw)
    return _record(uid, RESERVE_ACTION, target or f"creator-reserve:{sid}", v, "ledger_creator_reserve_record",
                   reserve_args(sid, v), signed=signed, approved=approved, before=before, after=after)


def adjust_values(kind: str, amount: int, **kw) -> dict:
    return {"kind": kind, "amount_inr_paise": amount, "reason": "test: an audited adjustment", **evidence(), "follows": None,
            "undoes": None, "recorded_at": None, "covers": None, "resolves": None, **kw}


def adjust_args(sid: str, v: dict) -> tuple:
    return (sid, *(v[k] for k in ("kind", "amount_inr_paise", "reason", "evidence_ref", "evidence_sha256", "follows", "undoes",
                                  "recorded_at", "covers", "resolves")))


def adjust(uid: str, sid: str, kind: str, amount: int, *, target=None, signed=None, approved=None, before=None, after=None, **kw) -> dict:
    v = adjust_values(kind, amount, **kw)
    params = {k: x for k, x in v.items() if k != "covers"} | {
        "currency": "INR", "covers_sha256": v["covers"] and hashlib.sha256(v["covers"].encode()).hexdigest()}
    return _record(uid, ADJUST_ACTION, target or f"creator-adjustment:{sid}", params,
                   "ledger_shadow_adjustment_record", adjust_args(sid, v), signed=signed, approved=approved, before=before, after=after)


def shown() -> dict:
    """What the owner sees and confirms, read as the schema owner."""
    with fixture_db() as conn:
        row = conn.execute("SELECT encode(sha256(convert_to(public.transcription_database(), 'UTF8')), 'hex'), "
                           "o_fingerprint, o_reserve_steps, o_adjustments, o_exports, o_exported_voids "
                           "FROM public.ledger_owner_records_state()").fetchone()
    return dict(zip(("database", "fingerprint_sha256", "reserve_steps", "adjustments", "exports", "exported_voids"), row))


def confirm(uid: str, *, signed=None, approved=None, before=None, after=None, **kw) -> dict:
    v = {**shown(), "reason": "test: compared with the register", **evidence(), **kw}
    params = {k: x for k, x in v.items() if k != "database"}
    return _record(uid, CONFIRM_ACTION, f"payout-restore:{v['database']}", params, "ledger_payout_restore_confirm",
                   (v["database"], *(params[k] for k in ("fingerprint_sha256", "reserve_steps", "adjustments", "exports",
                                                         "exported_voids", "reason", "evidence_ref", "evidence_sha256"))),
                   signed=signed, approved=approved, before=before, after=after)
