"""Shared ledger L1 (shadow, Razorpay only) on PostgreSQL: the approved OD-L1 rule (owner 2026-12-03), snapshotted
per-creator rates, the grants matrix, append-only entries and rates, postings fed from PAY-15's settled state,
exactly-once, cumulative and full reversals, the L1-L6 checker, and concurrency with PAY-15 settle.

Expected allocations are V1's own figures (G5 findings §1) or app.ledger.check's reference (itself pinned to those
figures and to an independent Decimal statement in test_ledger_units). Custom rates (10 %, 0 %, TDS) exist only through
the owner's audited rate rows, as the owner requires: no runtime path sets a rate."""

import os
import secrets
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from app.ledger import check
from app.payments.figures import REVERSAL_JOIN, REVERSED_INR
from tests.integration import (DOMAIN, db, fixture_db, live_session, make_donation, make_user, moderate, requires_db,
                               set_accounting, target)
from tests.onboarding.conftest import set_enforcement
from tests.payments.safeguard_standin import restore_confirmed
from tests.payments.test_accounting_db import _apply, _creator, _evidence, _paid, _ref, _settle
from tests.payments.test_activation_db import _revert, _run
from tests.stepup.test_stepup_db import present

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
LEDGER = "hyperchat_ledger"
POSTER = "hyperchat_ledger_poster"  # migration 0087
POST = "SELECT public.ledger_post_donation(%s)"
ROLES = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
         "hyperchat_readonly", "hyperchat_payrecovery", "hyperchat_paymonitor", "hyperchat_alertdelivery",
         "hyperchat_rates", "hyperchat_invoice_scan", LEDGER, POSTER,  # 0077 (D2): invoice scanner; 0087: poster
         "public")
NOLOGIN = (LEDGER, "hyperchat_history")  # hyperchat_history: 0114, the administrators' history reader
TABLE_PRIVS = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
TABLES = ("ledger_entries", "ledger_creator_rates")
RATE_INSERT = ("INSERT INTO public.ledger_creator_rates (streamer_id, fee_bp, tds_bp, effective_from, previous_fee_bp, "
               "previous_tds_bp, actor_user_id, actor_email, reason) VALUES (gen_random_uuid(), 0, 0, now(), 1100, 0, "
               "gen_random_uuid(), 'x@authtest.invalid', 'a runtime rate change')")
FUNCTIONS = {"public.ledger_post_donation(uuid)": {LEDGER}, "public.ledger_post_pending(integer)": {LEDGER, POSTER},
             "public.ledger_rule_creator(bigint, integer, integer)": set(),
             "public.ledger_rule_tds(bigint, integer)": {"hyperchat_readonly"},  # 0111
             "public.ledger_entries_append_only()": set(),
             "public.ledger_creator_rates_guard()": set(),
             "public.ledger_creator_rate_set(uuid, integer, timestamp with time zone, text, uuid)": {"hyperchat_app"},
             "public.ledger_admin_creator_rates(uuid, uuid, integer, integer)": {"hyperchat_app"},  # 0102
             "public.ledger_admin_creator_fee(uuid, uuid)": {"hyperchat_app"},  # 0154
             "public.ledger_admin_settlement_lines(uuid, text, text, integer, integer)": {"hyperchat_app"},  # 0155
             "public.ledger_settlement_sync_switch_set(text, boolean, text)": {"hyperchat_app"},  # 0156
             "public.ledger_settlement_sync_config_report(text, boolean)": {"hyperchat_settle"},  # 0156
             # 0072 (L2): the commission reversal seam and the refusing seams, owner-only
             "public.ledger_reversal_state(uuid)": set(),
             "public.ledger_holdback_apply(uuid, bigint)": set(),
             "public.ledger_carry_forward(uuid, bigint)": set(),
             "public.ledger_adjustment_post(uuid, bigint, text)": set(),
             "public.ledger_settlement_record(uuid, text)": set(),
             # 0122: the final shares, owner-only until the owner decides who runs them
             "public.ledger_fx_shares_settle(uuid)": set(), "public.ledger_fx_shares_settle_pending(integer)": set(),
             "public.ledger_fx_refund_settle(uuid)": set(), "public.ledger_fx_evidence_state(uuid)": set(),
             "public.ledger_fx_account_holds(uuid)": set(),
             "public.ledger_set_fx_shares(boolean,integer,text,text,text)": set(),
             "public.ledger_settlement_confirmed(bigint)": set(), "public.ledger_fx_settlement_usable(bigint)": set(),
             "public.ledger_settlement_receipt_verified(bigint)": set(),
             "public.ledger_fx_line_usable(bigint)": set(), "public.ledger_fx_rate_state(bigint,bigint)": set(),
             "public.ledger_fx_shares_pending_gated(integer)": {"hyperchat_ledger_poster"},
             # 0123: the held funds
             "public.ledger_held_sync(uuid)": set(), "public.ledger_set_held_funds(boolean,text,text,text)": set(),
             "public.ledger_held_pending_gated(integer)": {"hyperchat_ledger_poster"},
             "public.ledger_payout_exported(uuid,timestamp with time zone)": {"hyperchat_readonly"},
             "public.ledger_payout_donations(uuid,timestamp with time zone)": {"hyperchat_readonly"}}


# ── fixtures ────────────────────────────────────────────────────────────────────

def as_role(role: str) -> psycopg.Connection:
    """An autocommit connection acting as `role`. hyperchat_ledger is NOLOGIN in shadow mode (coordinator 2026-12-02),
    as is hyperchat_history: it is reached as the test cluster's admin (HYPERCHAT_TEST_VERIFY_ADMIN, the CI superuser) plus SET ROLE, which a
    superuser may do without any membership, so the role keeps none. Every other role logs in as itself."""
    if role not in NOLOGIN:
        return db(role)
    name, _ = target()
    conn = psycopg.connect(make_conninfo(os.environ["HYPERCHAT_TEST_VERIFY_ADMIN"], dbname=name), autocommit=True)
    conn.execute(f"SET ROLE {role}")
    assert conn.execute("SELECT current_user, current_database()").fetchone() == (role, name)
    return conn


def _post(did: str, role: str = LEDGER) -> str:
    with as_role(role) as conn:
        return conn.execute(POST, (did,)).fetchone()[0]


def _entries(did: str) -> list[tuple]:
    with fixture_db() as conn:
        return conn.execute("SELECT entry_kind, component, amount_minor, amount_inr_paise, source_version, "
                            "reversed_target_minor, mode, provider, account, fee_bp, tds_bp, rate_id "
                            "FROM public.ledger_entries WHERE donation_id = %s ORDER BY id", (did,)).fetchall()


def _sums(did: str) -> dict:
    """{(kind, component): (minor, inr)}, reversals summed."""
    out = {}
    for kind, comp, minor, inr, *_ in _entries(did):
        m, i = out.get((kind, comp), (0, 0))
        out[(kind, comp)] = (m + minor, i + inr)
    return out


def _paid_in(sid: str, amount: str, amount_inr: str, currency: str, at=None, name: str = "Donor") -> tuple[str, str]:
    """A paid V2 Razorpay donation in any supported currency (as _paid, which is INR only), checkout time `at`."""
    did = make_donation(sid, Decimal(amount_inr), payment="pending", currency=currency, amount=Decimal(amount), at=at,
                        name=name)
    pid = "pay_TESTledg" + secrets.token_hex(5)
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET payment_account = 'primary', provider_order_id = %s WHERE id = %s",
                     ("order_TESTledg" + secrets.token_hex(5), did))
        conn.execute("UPDATE public.donations SET payment_status = 'success', provider_payment_id = %s, "
                     "moderation_status = 'approved' WHERE id = %s", (pid, did))
    return did, pid


def _refund(did: str, pid: str, cumulative: int, refs: list, currency: str = "INR") -> None:
    """A processed refund bringing PAY-15's cumulative reversal to `cumulative` (refunds sum), applied by the API
    role."""
    already = sum(a for _, a in refs)
    ref = _ref("refund")
    _evidence(did, pid, "refund", ref, "processed", cumulative - already, currency=currency)
    refs.append((ref, cumulative - already))
    assert _apply(did, cumulative, refs=tuple(r for r, _ in refs)) == "evaluation"


def _pay15_reversed_inr_paise(did: str) -> int:
    """PAY-15's own figure for the donation now (app.payments.figures.REVERSED_INR), in paise."""
    with db("hyperchat_readonly") as conn:
        return int(conn.execute(f"SELECT {REVERSED_INR} * 100 FROM public.donations d {REVERSAL_JOIN} "
                                "WHERE d.id = %s", (did,)).fetchone()[0])


SET_RATE = "SELECT o_result, o_rate_id FROM public.ledger_creator_rate_set(%s, %s, %s, %s, %s)"


def _admin(active: bool = True, role: str = "admin") -> str:
    """Signed in, so each refusal is for the account itself."""
    user_id = make_user(f"ledger-{role}-{secrets.token_hex(4)}{DOMAIN}", role=role, is_active=active)
    live_session(user_id)
    return user_id


def fee_params(fee_bp, at, reason: str) -> dict:
    """What an approval of this fee change is bound to (the creator is the target)."""
    return {"fee_bp": fee_bp, "reason": reason.strip(),
            "effective_from": at and at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}


def _rate_set(sid: str, fee_bp, actor: str, *, at=None, reason: str = "test: an audited rate change",
              approved: bool = True) -> tuple:
    """The admin path (L-FEE-1): the API role presents the actor's passkey grant (required since 0102) and calls the
    definer with the acting user; (result, rate id). approved=False presents none: for a refusal that comes first."""
    with db("hyperchat_app") as conn, conn.transaction():
        if approved:
            present(conn, actor, "creator.fee_rate.set", f"creator:{sid}", fee_params(fee_bp, at, reason))
        return conn.execute(SET_RATE, (sid, fee_bp, at, reason, actor)).fetchone()


def _set_rate(sid: str, fee_bp: int, tds_bp: int = 0) -> tuple[int, datetime]:
    """A rate in force from now (the database's clock); (rate id, effective_from). A donation must be created after
    effective_from to fall under it. TDS > 0 has no path yet (L-TDS-1: the definer writes 0), so a TDS row is written
    as the owner with the definer's marker: test-only, to exercise the rule the owner approved for TDS."""
    if tds_bp == 0:
        result, rate_id = _rate_set(sid, fee_bp, _admin())
        assert result == "set", result
    else:
        with fixture_db() as conn, conn.transaction():
            conn.execute("SELECT set_config('hyperchat.ledger_rate_writer', 'ledger_creator_rate_set', true)")
            rate_id = conn.execute(
                "INSERT INTO public.ledger_creator_rates (streamer_id, fee_bp, tds_bp, effective_from, previous_fee_bp, "
                "previous_tds_bp, actor_user_id, actor_email, reason) VALUES (%s, %s, %s, now(), 1100, 0, "
                "gen_random_uuid(), 'test@authtest.invalid', 'test: a TDS rate (no path before L-TDS-1)') "
                "RETURNING id", (sid, fee_bp, tds_bp)).fetchone()[0]
    with fixture_db() as conn:
        return rate_id, conn.execute("SELECT effective_from FROM public.ledger_creator_rates WHERE id = %s",
                                     (rate_id,)).fetchone()[0]


def _rate_row(rate_id: int) -> dict:
    with fixture_db() as conn:
        cur = conn.execute("SELECT * FROM public.ledger_creator_rates WHERE id = %s", (rate_id,))
        return dict(zip([c.name for c in cur.description], cur.fetchone()))


def _alloc(did: str) -> dict:
    """{component: (minor, inr)} of the four allocation rows, and the snapshot (fee_bp, tds_bp, rate_id)."""
    rows = [r for r in _entries(did) if r[0] != "component_reversal"]
    assert {r[9:12] for r in rows} and len({r[9:12] for r in rows}) == 1
    return {r[1]: (r[2], r[3]) for r in rows} | {"snapshot": rows[0][9:12]}


def _check() -> dict:
    with db("hyperchat_readonly") as conn:
        return check.run(conn)


def _assert_mirrors_pay15(did: str) -> None:
    """L1 and L3 for one donation, from the entries directly."""
    s, a = _sums(did), _alloc(did)
    fee, tds, _ = a["snapshot"]
    g, p, c, t = (s[("gross_recognized", "gross")], s[("platform_allocation", "platform")],
                  s[("creator_entitlement", "creator")], s[("tds_withheld", "tds")])
    rg, rp, rc, rt = (s.get(("component_reversal", k), (0, 0)) for k in ("gross", "platform", "creator", "tds"))
    for u in (0, 1):
        assert g[u] == p[u] + c[u] + t[u] and rg[u] == rp[u] + rc[u] + rt[u]
        assert 0 <= rc[u] <= c[u] and 0 <= rt[u] <= t[u] and 0 <= rp[u] <= p[u]
        assert (c[u], t[u]) == (check.creator_share(g[u], fee, tds), check.tds_share(g[u], tds))  # the OD-L1 rule
        rest = g[u] - rg[u]  # cumulative: the original minus the rule on what remains
        assert (rc[u], rt[u]) == (c[u] - check.creator_share(rest, fee, tds), t[u] - check.tds_share(rest, tds))
    with db("hyperchat_readonly") as conn:
        applied = conn.execute("SELECT COALESCE(max(applied_reversed_paise), 0) FROM public.donation_reversals "
                               "WHERE donation_id = %s", (did,)).fetchone()[0]
    assert rg == (applied, _pay15_reversed_inr_paise(did))


# ── grants matrix: only the poster writes, only the read-only role reads, no creator-facing role sees anything ──

@pytest.mark.parametrize("role", ROLES)
def test_grants_matrix(role):
    with fixture_db() as conn:
        def has(sql, *args):
            return conn.execute(sql, args).fetchone()[0]
        for t in TABLES:  # no role writes a rate or an entry directly; only readonly reads (checker, audit trail)
            table = {p for p in TABLE_PRIVS if has("SELECT has_table_privilege(%s, %s, %s)", role, f"public.{t}", p)}
            assert table == ({"SELECT"} if role == "hyperchat_readonly" else set()), t
            assert not any(has("SELECT has_sequence_privilege(%s, %s, %s)", role, f"public.{t}_id_seq", p)
                           for p in ("USAGE", "SELECT", "UPDATE")), t
        for fn, holders in FUNCTIONS.items():
            assert has("SELECT has_function_privilege(%s, %s, 'EXECUTE')", role, fn) == (role in holders), fn
        if role == LEDGER:  # the poster reads nothing directly: every fact comes through the owner's writer
            for rel in ("donations", "donation_reversals", "donation_credit_events", "payment_accounting_state"):
                assert not has("SELECT has_table_privilege(%s, %s, 'SELECT')", role, f"public.{rel}"), rel


def test_the_ledger_role_has_no_memberships_and_no_attributes():
    with fixture_db() as conn:
        assert conn.execute("SELECT rolinherit, rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls, "
                            "rolcanlogin FROM pg_roles WHERE rolname = %s", (LEDGER,)).fetchone() == (
            False, False, False, False, False, False, False)  # NOLOGIN, NOINHERIT, no attribute
        assert conn.execute("SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid IN (m.roleid, m.member) "
                            "WHERE r.rolname = %s", (LEDGER,)).fetchone()[0] == 0
    with pytest.raises(psycopg.OperationalError, match="not permitted to log in"):
        db(LEDGER)


@pytest.mark.parametrize("role, sql", [
    (LEDGER, "SELECT count(*) FROM public.ledger_entries"),
    (LEDGER, "INSERT INTO public.ledger_entries (donation_id) VALUES (gen_random_uuid())"),
    (LEDGER, "SELECT count(*) FROM public.donations"),
    ("hyperchat_app", "SELECT count(*) FROM public.ledger_entries"),
    ("hyperchat_worker", "SELECT public.ledger_post_pending(1)"),
    ("hyperchat_app", "SELECT public.ledger_post_donation(gen_random_uuid())"),
    ("hyperchat_readonly", "SELECT public.ledger_post_donation(gen_random_uuid())"),
    ("hyperchat_readonly", "DELETE FROM public.ledger_entries"),
    ("hyperchat_app", RATE_INSERT),
    ("hyperchat_app", "UPDATE public.ledger_creator_rates SET fee_bp = 0"),
    ("hyperchat_app", "DELETE FROM public.ledger_creator_rates"),
    ("hyperchat_worker", "SELECT count(*) FROM public.ledger_creator_rates"),
    (LEDGER, RATE_INSERT),
])
def test_runtime_roles_are_refused(role, sql):
    with as_role(role) as conn:
        conn.execute("SET default_transaction_read_only = off")  # the privilege is what refuses, not readonly's default
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql)


@pytest.mark.parametrize("sql", ["UPDATE public.ledger_entries SET amount_minor = 0",
                                 "DELETE FROM public.ledger_entries", "TRUNCATE public.ledger_entries"])
def test_entries_are_append_only_for_the_owner_too(sql):
    did, _ = _paid(_creator())
    assert _post(did) == "recognized"
    with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
        conn.execute(sql)
    assert len(_entries(did)) == 4


@pytest.mark.parametrize("sql", ["UPDATE public.ledger_creator_rates SET fee_bp = 0",
                                 "DELETE FROM public.ledger_creator_rates", "TRUNCATE public.ledger_creator_rates"])
def test_rates_are_append_only_for_the_owner_too(sql):
    _set_rate(_creator(), 1000, 0)
    with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
        conn.execute(sql)


def test_the_owners_direct_insert_is_refused_only_the_admin_definer_writes_a_rate():
    """L-FEE-1: enforced in the database, for the schema owner too (no grant to any role, and a guard on the marker
    only ledger_creator_rate_set sets)."""
    with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="only through"):
        conn.execute("INSERT INTO public.ledger_creator_rates (streamer_id, fee_bp, tds_bp, effective_from, "
                     "previous_fee_bp, previous_tds_bp, actor_user_id, actor_email, reason) VALUES (%s, 1000, 0, "
                     "now(), 1100, 0, gen_random_uuid(), 'x@authtest.invalid', 'a direct owner insert')",
                     (_creator(),))


def test_a_rate_is_never_backdated_not_even_through_the_marker():
    with fixture_db() as conn, conn.transaction(), pytest.raises(psycopg.errors.CheckViolation,
                                                                 match="never retroactively"):
        conn.execute("SELECT set_config('hyperchat.ledger_rate_writer', 'ledger_creator_rate_set', true)")
        conn.execute("INSERT INTO public.ledger_creator_rates (streamer_id, fee_bp, tds_bp, effective_from, "
                     "previous_fee_bp, previous_tds_bp, actor_user_id, actor_email, reason) VALUES (%s, 1000, 0, "
                     "now() - interval '1 second', 1100, 0, gen_random_uuid(), 'x@authtest.invalid', 'a backdated "
                     "rate')", (_creator(),))


# ── L-FEE-1 (owner 2026-12-04, Amendment A2): only an active admin, with step-up, prospective, audited ──

def test_an_admin_sets_a_rate_and_the_audit_row_is_complete():
    sid, admin = _creator(), _admin()
    with fixture_db() as conn:
        email = conn.execute("SELECT email::text FROM public.users WHERE id = %s", (admin,)).fetchone()[0]
    result, first = _rate_set(sid, 1000, admin, reason="  L-FEE-2 verified V1 rate of 10 %  ")
    assert result == "set"
    row = _rate_row(first)
    assert (str(row["streamer_id"]), row["fee_bp"], row["tds_bp"]) == (sid, 1000, 0)
    assert (row["previous_rate_id"], row["previous_fee_bp"], row["previous_tds_bp"]) == (None, 1100, 0)  # the default
    assert (str(row["actor_user_id"]), row["actor_email"], row["reason"]) == (admin, email,
                                                                             "L-FEE-2 verified V1 rate of 10 %")
    with fixture_db() as conn:  # 0102: the actor's own grant, claimed by this write, in draft too
        assert conn.execute("SELECT user_id::text, claimed_anchor FROM public.stepup_grants WHERE id = %s",
                            (row["stepup_grant_id"],)).fetchone() == (admin, "ledger_creator_rates.set")
    assert row["effective_from"] <= row["recorded_at"] + timedelta(seconds=1)
    result, second = _rate_set(sid, 0, admin)
    assert result == "set"
    row = _rate_row(second)
    assert (row["previous_rate_id"], row["previous_fee_bp"], row["fee_bp"]) == (first, 1000, 0)


@pytest.mark.parametrize("who", ["creator_owner", "linked_account", "inactive_admin", "unknown"])
def test_creators_linked_accounts_and_anyone_but_an_active_admin_are_refused(who):
    sid = _creator()
    actor = {"creator_owner": lambda: make_user(f"ledger-owner-{secrets.token_hex(4)}{DOMAIN}", role="streamer",
                                                 streamer_id=sid),
             "linked_account": lambda: _admin(role="user"),
             "inactive_admin": lambda: _admin(active=False),
             "unknown": lambda: "00000000-0000-4000-8000-0000000000ab"}[who]()
    assert _rate_set(sid, 0, actor, approved=False) == ("not_authorized", None)
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.ledger_creator_rates WHERE streamer_id = %s",
                            (sid,)).fetchone()[0] == 0


@pytest.mark.parametrize("role", ["hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
                                  "hyperchat_readonly", LEDGER])
def test_no_runtime_role_but_the_api_may_call_the_rate_definer(role):
    with as_role(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(SET_RATE, (_creator(), 0, None, "a runtime rate change", _admin()))


@pytest.mark.parametrize("fee, at, reason, expect", [
    (10001, None, "a valid reason here", "invalid_rate"),
    (-1, None, "a valid reason here", "invalid_rate"),
    (1000, None, "too short", "reason_required"),
    (1000, None, "   ", "reason_required"),
    (1000, "past", "a valid reason here", "effective_in_past"),
    (1100, None, "a valid reason here", "unchanged"),  # the default already applies: no audit noise
])
def test_bad_rate_changes_are_refused_and_write_nothing(fee, at, reason, expect):
    sid = _creator()
    when = None
    if at == "past":
        with fixture_db() as conn:
            when = conn.execute("SELECT now() - interval '1 minute'").fetchone()[0]
    assert _rate_set(sid, fee, _admin(), at=when, reason=reason, approved=False) == (expect, None)
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.ledger_creator_rates WHERE streamer_id = %s",
                            (sid,)).fetchone()[0] == 0


def test_a_schedule_is_never_rewritten_a_new_rate_comes_after_the_newest():
    sid, admin = _creator(), _admin()
    with fixture_db() as conn:
        later, sooner = conn.execute("SELECT now() + interval '2 days', now() + interval '1 day'").fetchone()
    assert _rate_set(sid, 1000, admin, at=later)[0] == "set"
    assert _rate_set(sid, 0, admin, at=sooner, approved=False) == ("not_after_latest", None)
    assert _rate_set(sid, 1100, admin, at=later + timedelta(days=1))[0] == "set"


def test_an_unknown_creator_is_refused():
    unknown = "00000000-0000-4000-8000-0000000000cd"
    assert _rate_set(unknown, 1000, _admin(), approved=False) == ("not_found", None)


def test_enforced_step_up_refuses_a_rate_change_without_its_grant():
    sid, admin = _creator(), _admin()
    set_enforcement("active")
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="step-up required"):
            _rate_set(sid, 1000, admin, approved=False)
    finally:
        set_enforcement("draft")
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.ledger_creator_rates WHERE streamer_id = %s",
                            (sid,)).fetchone()[0] == 0


@pytest.mark.parametrize("column, value", [("mode", "'live'"), ("provider", "'stripe'"), ("account", "'stripe'"),
                                           ("fee_bp", "NULL"), ("tds_bp", "9000")])
def test_no_authoritative_or_non_razorpay_entry_can_exist(column, value):
    """Shadow only and each provider with its own account (0083: Stripe joins, with account 'stripe') are CHECKs, not
    conventions: not even the owner can write a Razorpay row with a Stripe provider or account."""
    did, _ = _paid(_creator())
    _post(did)
    cols = {"donation_id": "gen_random_uuid()", "streamer_id": "streamer_id", "entry_kind": "'gross_recognized'",
            "component": "'gross'", "currency": "currency", "amount_minor": "1", "amount_inr_paise": "1",
            "provider": "provider", "account": "account", "provider_payment_id": "provider_payment_id",
            "source_version": "0", "rule_digest": "rule_digest", "mode": "mode", "fee_bp": "1100", "tds_bp": "0"}

    def insert(overrides):
        c = {**cols, **overrides}
        conn.execute(f"INSERT INTO public.ledger_entries ({', '.join(c)}) SELECT {', '.join(c.values())} "
                     "FROM public.ledger_entries WHERE donation_id = %s LIMIT 1", (did,))

    with fixture_db() as conn, conn.transaction(force_rollback=True):
        insert({})  # control: the same row with its own values is accepted (rolled back)
        with pytest.raises(psycopg.errors.CheckViolation):
            insert({column: value})


# ── recognition ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("amount, amount_inr, currency", [
    ("100", "100", "INR"), ("1", "1", "INR"), ("99.99", "99.99", "INR"), ("12345.67", "12345.67", "INR"),
    ("5", "445.37", "USD"), ("0.01", "0.94", "EUR"), ("19.99", "2258.87", "GBP")])
def test_recognition_conserves_in_both_units_and_is_posted_once(amount, amount_inr, currency):
    sid = _creator()
    did, pid = _paid_in(sid, amount, amount_inr, currency)
    assert _post(did) == "recognized"
    assert _post(did) == "unchanged"  # exactly once
    rows = _entries(did)
    assert [(r[0], r[1], r[4], r[5], r[6], r[7], r[8], r[9], r[10], r[11]) for r in rows] == [
        (k, c, 0, None, "shadow", "razorpay", "primary", 1100, 0, None)  # the OD-L1 default: no rate recorded
        for k, c in (("gross_recognized", "gross"), ("creator_entitlement", "creator"), ("tds_withheld", "tds"),
                     ("platform_allocation", "platform"))]
    a = _alloc(did)
    gross = (int(Decimal(amount) * 100), int(Decimal(amount_inr) * 100))
    assert a["gross"] == gross
    for u in (0, 1):  # the rule applies separately to the payment currency and to INR
        c = check.creator_share(gross[u], 1100, 0)
        assert (a["creator"][u], a["tds"][u], a["platform"][u]) == (c, 0, gross[u] - c)
    if currency == "INR":
        assert a["creator"][0] == a["creator"][1]  # INR donations: both legs identical


@pytest.mark.parametrize("gross, creator, platform", [
    ("100.00", 8900, 1100), ("99.99", 8899, 1100), ("100.01", 8901, 1100), ("25.50", 2270, 280),
    ("101.99", 9077, 1122), ("1234.56", 109876, 13580)])
def test_v1s_published_figures(gross, creator, platform):
    """G5 findings §1: V1's own per-donation figures at 11 %, reproduced to the paisa (V1's rounding, OD-L1)."""
    did, _ = _paid_in(_creator(), gross, gross, "INR")
    assert _post(did) == "recognized"
    a = _alloc(did)
    assert a["creator"] == (creator, creator) and a["platform"] == (platform, platform) and a["tds"] == (0, 0)


def test_a_foreign_donation_allocates_its_own_inr_not_v1s_converted_net():
    """V2 allocates amount_inr (PAY-15's checkout conversion) under the rule; it does NOT reproduce V1's currency-first
    rounding. USD 1.00 at 89.074 (amount_inr 89.07): V1 rounds the net to USD 0.89 and converts it to INR 79.28;
    V2's creator INR is the rule on 8907 paise = 7927 (INR 79.27). The USD leg is the rule on 100 cents = 89."""
    did, _ = _paid_in(_creator(), "1.00", "89.07", "USD")
    assert _post(did) == "recognized"
    a = _alloc(did)
    assert a["gross"] == (100, 8907) and a["creator"] == (89, 7927) and a["platform"] == (11, 980)
    v1_creator_inr = int((Decimal("0.89") * Decimal("89.074")).quantize(Decimal("0.01")) * 100)
    assert v1_creator_inr == 7928 != a["creator"][1]  # the documented, expected difference (L-FX-1)


@pytest.mark.parametrize("kind", ["imported", "unpaid", "ambiguous", "absent"])
def test_out_of_scope_donations_are_never_posted(kind):
    sid = _creator()
    if kind == "imported":
        did, _ = _paid(sid, provenance="imported")
    elif kind == "ambiguous":
        did, _ = _paid(sid, provenance="none")
    elif kind == "unpaid":
        did = make_donation(sid, 100, payment="pending")
    else:
        did = "00000000-0000-4000-8000-00000000abcd"
    assert _post(did) == {"imported": "imported", "unpaid": "not_paid", "ambiguous": "out_of_scope",
                          "absent": "absent"}[kind]
    assert _entries(did) == []


# ── reversals: PAY-15 is the authority; the ledger mirrors its cumulative value ──

@pytest.mark.parametrize("amount, amount_inr, currency, steps", [
    ("100", "100", "INR", [2500, 2500, 7000, 10000]),
    ("1234.56", "1234.56", "INR", [1, 50, 61728, 123455, 123456]),
    ("99.99", "99.99", "INR", [1, 3333, 9999]),
    ("5", "445.37", "USD", [1, 250, 499, 500]),
    ("19.99", "2258.87", "GBP", [777, 1999]),
])
def test_refunds_post_proportional_component_reversals_matching_pay15(amount, amount_inr, currency, steps):
    did, pid = _paid_in(_creator(), amount, amount_inr, currency)
    _post(did)
    refs = []
    for target in steps:
        if target != sum(a for _, a in refs):
            _refund(did, pid, target, refs, currency)
        _post(did)
        assert _post(did) == "unchanged"
        _assert_mirrors_pay15(did)
    assert _check()["ok"]


def test_a_reversal_that_falls_and_rises_again_is_mirrored_each_time():
    """lost (2500), won (0), lost again at a later phase (2500): the same cumulative value twice is not a duplicate."""
    did, pid = _paid(_creator())
    _post(did)
    ref = _ref("dispute")
    _evidence(did, pid, "dispute", ref, "lost", deducted=2500, at=1)
    assert _apply(did, 2500, refs=(ref,)) == "evaluation" and _post(did) == "reversed"
    _evidence(did, pid, "dispute", ref, "won", deducted=2500, at=2, phase="pre_arbitration")
    assert _apply(did, 0) == "evaluation" and _post(did) == "reversed"
    _assert_mirrors_pay15(did)
    _evidence(did, pid, "dispute", ref, "lost", deducted=2500, at=3, phase="arbitration")
    assert _apply(did, 2500, refs=(ref,)) == "evaluation" and _post(did) == "reversed"
    _assert_mirrors_pay15(did)
    gross_steps = [(r[2], r[5]) for r in _entries(did) if r[0] == "component_reversal" and r[1] == "gross"]
    assert gross_steps == [(2500, 2500), (-2500, 0), (2500, 2500)]
    assert _check()["ok"]


def test_a_held_donation_posts_nothing_new_until_resolved():
    did, pid = _paid(_creator())
    _post(did)
    refs = []
    _refund(did, pid, 2500, refs)
    assert _apply(did, None, hold="H-CONFLICT") == "hold"
    assert _post(did) == "held" and not any(r[0] == "component_reversal" for r in _entries(did))
    report = _check()
    assert report["ok"] and report["held"]["donations"] == [did]
    assert _apply(did, 2500, refs=tuple(r for r, _ in refs)) == "resolved"
    assert _post(did) == "reversed"
    _assert_mirrors_pay15(did)


def _pending() -> dict:
    with as_role(LEDGER) as conn:
        return conn.execute("SELECT public.ledger_post_pending(1000)").fetchone()[0]


def test_pay15s_revert_is_mirrored_back_to_zero_by_the_batch_poster():
    """payment_accounting_revert (0034, frozen, an operator run) sets PAY-15's reversal back to 0: the ledger posts the
    negative step, so every component's cumulative reversal returns to 0 and never goes below it."""
    did, pid = _paid(_creator())
    refs = []
    _refund(did, pid, 4000, refs)
    _post(did)
    _assert_mirrors_pay15(did)
    set_accounting("frozen")
    assert _revert(did, _run("revert", did)) == "reverted"
    _pending()
    assert _post(did) == "unchanged"
    _assert_mirrors_pay15(did)
    gross_steps = [(r[2], r[5]) for r in _entries(did) if r[0] == "component_reversal" and r[1] == "gross"]
    assert gross_steps == [(4000, 4000), (-4000, 0)]
    assert all(v == (0, 0) for (k, _), v in _sums(did).items() if k == "component_reversal")
    assert _check()["ok"]


def test_a_revert_of_a_held_lost_dispute_posts_only_the_return_to_zero():
    """Refunds-only (dispute_mode hold): a refund is mirrored, a lost dispute is held (H-DISPUTE-MODE, nothing new
    posted), then the operator reverts: the hold clears with PAY-15's reversal at 0, and the ledger follows."""
    set_accounting("active", "hold")
    did, pid = _paid(_creator())
    _evidence(did, pid, "refund", _ref("refund"), "processed", 4000)
    assert _settle(did) == "evaluation" and _post(did) == "recognized_reversed"
    _evidence(did, pid, "dispute", _ref("dispute"), "lost", 10000, deducted=6000)
    assert _settle(did) == "hold" and _post(did) == "held"
    assert [r[2] for r in _entries(did) if r[:2] == ("component_reversal", "gross")] == [4000]
    set_accounting("frozen")
    assert _revert(did, _run("revert", did)) == "reverted"
    assert _post(did) == "reversed"
    _assert_mirrors_pay15(did)
    assert [r[2] for r in _entries(did) if r[:2] == ("component_reversal", "gross")] == [4000, -4000]
    assert _check()["ok"]


# ── L2 seams (0072): the commission reversal seam and the open decisions' refusing seams ──

STATE = "SELECT * FROM public.ledger_reversal_state(%s)"


def test_the_reversal_state_seam_returns_what_the_ledger_mirrored_not_pay15():
    did, pid = _paid(_creator())
    with fixture_db() as conn:
        assert conn.execute(STATE, (did,)).fetchone() is None  # not recognized: no row
    _post(did)
    refs = []
    _refund(did, pid, 2500, refs)
    with fixture_db() as conn:
        assert conn.execute(STATE, (did,)).fetchone()[:5] == (0, 10000, 10000, 0, 0)  # PAY-15 moved, not yet posted
    _post(did)
    s, source = _sums(did), max(r[4] for r in _entries(did))
    with fixture_db() as conn:
        row = conn.execute(STATE, (did,)).fetchone()
    assert source > 0 and row == (source, *s[("gross_recognized", "gross")], *s[("component_reversal", "gross")],
                                  *s[("platform_allocation", "platform")], *s[("component_reversal", "platform")])


def test_commission_rows_never_move_the_reversal_state():
    """0073's sibling poster writes commission rows into ledger_entries: an accrual (source 0) and, later, commission
    reversals keyed on a PAY-15 event. Neither may move any output of the seam (coordinator 2026-12-04)."""
    did, pid = _paid(_creator())
    _post(did)
    _refund(did, pid, 2500, [])
    _post(did)
    with fixture_db() as conn:
        before = conn.execute(STATE, (did,)).fetchone()
        for kind, minor, source in (("agency_commission_accrued", 500, 0),
                                    ("component_reversal", 125, before[0] + 10**9)):  # newer than any share row
            conn.execute(
                "INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, "
                "amount_minor, amount_inr_paise, provider, account, provider_payment_id, source_version, "
                "reversed_target_minor, agreement_id, rate_bp, rule_digest) SELECT donation_id, streamer_id, %s, "
                "'commission', currency, %s, %s, provider, account, provider_payment_id, %s, %s, gen_random_uuid(), "
                "500, rule_digest FROM public.ledger_entries WHERE donation_id = %s AND entry_kind = "
                "'gross_recognized'", (kind, minor, minor, source, 2500 if source else None, did))
        assert conn.execute(STATE, (did,)).fetchone() == before


def test_the_reversal_state_seam_holds_the_posters_lock_until_its_transaction_ends():
    """A commission posting that read the seam writes before the poster can post anything for the donation."""
    did, _ = _paid(_creator())
    with fixture_db() as seam, seam.transaction():
        seam.execute(STATE, (did,))
        with as_role(LEDGER) as poster:
            poster.execute("SET lock_timeout = '300ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                poster.execute(POST, (did,))
    assert _post(did) == "recognized"


@pytest.mark.parametrize("sql, on, decision", [
    ("SELECT public.ledger_holdback_apply(%s, 100)", "donation", "OD-L2"),
    ("SELECT public.ledger_carry_forward(%s, 100)", "creator", "OD-L3"),
    ("SELECT public.ledger_adjustment_post(%s, 100, 'a test adjustment')", "creator", "L-ADJ-1"),
    ("SELECT public.ledger_settlement_record(%s, 'setl_TEST')", "donation", "G2"),
])
def test_the_open_decisions_seams_refuse_the_owner_too_and_write_nothing(sql, on, decision):
    sid = _creator()
    did, _ = _paid(sid)
    _post(did)
    before = _entries(did)
    with fixture_db() as conn:
        with pytest.raises(psycopg.errors.FeatureNotSupported, match=decision):
            conn.execute(sql, (did if on == "donation" else sid,))
    assert _entries(did) == before


def test_a_hold_survives_moderation_moving_the_frozen_credit():
    """PAY-15's worked example C: a refund applied, then held, then the creator rejects and re-approves the donation.
    The credit writer's own rows (0031) carry the frozen reversal with no hold columns; the poster must still see the
    hold (donation_reversals is the state) and post nothing until it is resolved."""
    did, pid = _paid(_creator())
    _post(did)
    refs = []
    _refund(did, pid, 2500, refs)
    assert _apply(did, None, hold="H-CONFLICT") == "hold"
    moderate(did, "rejected")
    moderate(did, "approved")
    assert _post(did) == "held" and not any(r[0] == "component_reversal" for r in _entries(did))
    report = _check()
    assert report["ok"] and report["held"]["donations"] == [did] and report["behind"]["reversal_lag"] == 0
    assert _apply(did, 2500, refs=tuple(r for r, _ in refs)) == "resolved"
    assert _post(did) == "reversed"
    _assert_mirrors_pay15(did)


def test_a_reversal_settled_before_recognition_is_posted_with_it():
    did, pid = _paid(_creator())
    _refund(did, pid, 4000, [])
    assert _post(did) == "recognized_reversed"
    _assert_mirrors_pay15(did)


def test_a_full_refund_reverses_every_component_exactly():
    did, pid = _paid_in(_creator(), "99.99", "99.99", "INR")
    _post(did)
    refs = []
    for target in (3333, 9999):
        _refund(did, pid, target, refs)
        _post(did)
    s, a = _sums(did), _alloc(did)
    for k in ("gross", "creator", "tds", "platform"):
        assert s[("component_reversal", k)] == a[k], k  # every component nets to zero, both units
    _assert_mirrors_pay15(did)
    assert _check()["ok"]


# ── snapshotted per-creator rates: the owner's audited rows only, never retroactive ──

@pytest.mark.parametrize("fee, tds, gross, expect", [
    (1100, 0, "99.99", (8899, 0, 1100)),     # 11 % set explicitly (after a 10 % rate: a real change)
    (1000, 0, "99.99", (8999, 0, 1000)),     # 10 %
    (0, 0, "99.99", (9999, 0, 0)),           # 0 %: the creator keeps everything, no platform share
    (1100, 100, "99.99", (8799, 100, 1100)),  # TDS 1 %, rounded half away from zero (99.99 -> 100)
    (1100, 50, "123.45", (10925, 62, 1358)),  # TDS 0.5 %: 61.725 -> 62
])
def test_a_custom_rate_is_snapshotted_from_the_rate_row(fee, tds, gross, expect):
    sid = _creator()
    if fee == 1100 and tds == 0:  # 11 % from the default is 'unchanged': go through 10 % first
        _set_rate(sid, 1000)
    rate_id, since = _set_rate(sid, fee, tds)
    did, _ = _paid_in(sid, gross, gross, "INR", at=since + timedelta(seconds=1))
    assert _post(did) == "recognized"
    a = _alloc(did)
    assert (a["creator"][0], a["tds"][0], a["platform"][0]) == expect and a["snapshot"] == (fee, tds, rate_id)
    assert _check()["ok"]


def test_a_later_rate_never_reaches_an_earlier_donation():
    """Historical rate change: the rate in force at CHECKOUT is snapshotted, whatever the posting time; a later rate
    changes neither an unposted earlier donation nor a posted one, and a refund after the change uses the snapshot."""
    sid = _creator()
    with fixture_db() as conn:
        db_now = conn.execute("SELECT now()").fetchone()[0]
    early, epid = _paid_in(sid, "99.99", "99.99", "INR", at=db_now - timedelta(minutes=1))
    posted, ppid = _paid_in(sid, "100.01", "100.01", "INR", at=db_now - timedelta(minutes=1))
    assert _post(posted) == "recognized"
    rate_id, since = _set_rate(sid, 1000, 0)
    late, _ = _paid_in(sid, "99.99", "99.99", "INR", at=since + timedelta(seconds=1))
    assert _post(early) == "recognized" and _post(late) == "recognized"  # early is posted AFTER the rate change
    assert _alloc(early)["snapshot"] == (1100, 0, None) and _alloc(early)["creator"] == (8899, 8899)
    assert _alloc(late)["snapshot"] == (1000, 0, rate_id) and _alloc(late)["creator"] == (8999, 8999)
    before = _entries(posted)
    assert _post(posted) == "unchanged" and _entries(posted) == before
    _refund(posted, ppid, 5000, [])
    assert _post(posted) == "reversed"
    _assert_mirrors_pay15(posted)  # checks the reversal against the 11 % snapshot, not the current 10 %
    assert _check()["ok"]


def test_with_tds_a_partial_refund_that_would_leave_a_slice_is_refused_until_l_tds_1():
    """TDS 1 % on INR 0.50 allocates (44, 1, 5); a 0.01 refund would make the rule on 0.49 give (43, 0, 6), growing
    the platform's slice, so the poster refuses that step ('refused_rule_bounds', nothing written) and the checker
    reports the donation as behind. A full refund is always inside the bounds and reverses everything."""
    sid = _creator()
    _, since = _set_rate(sid, 1100, 100)
    did, pid = _paid_in(sid, "0.50", "0.50", "INR", at=since + timedelta(seconds=1))
    assert _post(did) == "recognized" and _alloc(did)["creator"] == (44, 44) and _alloc(did)["tds"] == (1, 1)
    refs = []
    _refund(did, pid, 1, refs)
    before = _entries(did)
    assert _post(did) == "refused_rule_bounds" and _entries(did) == before
    assert _check()["behind"]["reversal_lag_donations"] == [did]
    _refund(did, pid, 50, refs)
    assert _post(did) == "reversed"
    s, a = _sums(did), _alloc(did)
    assert all(s[("component_reversal", k)] == a[k] for k in ("gross", "creator", "tds", "platform"))
    assert _check()["ok"]


def test_the_batch_poster_posts_only_what_is_pending():
    sid = _creator()
    paid = [_paid(sid)[0] for _ in range(3)]
    imported, _ = _paid(sid, provenance="imported")
    with as_role(LEDGER) as conn:
        assert conn.execute("SELECT public.ledger_post_pending(2)").fetchone()[0] == {"recognized": 2}
        assert conn.execute("SELECT public.ledger_post_pending(10)").fetchone()[0] == {"recognized": 1}
        assert conn.execute("SELECT public.ledger_post_pending(10)").fetchone()[0] == {}
        for bad in (0, 1001, None):
            with pytest.raises(psycopg.errors.InvalidParameterValue):
                conn.execute("SELECT public.ledger_post_pending(%s)", (bad,))
    assert all(len(_entries(d)) == 4 for d in paid) and _entries(imported) == []
    did, pid = paid[0], None
    with fixture_db() as conn:
        pid = conn.execute("SELECT provider_payment_id FROM public.donations WHERE id = %s", (did,)).fetchone()[0]
    _refund(did, pid, 1000, [])
    with as_role(LEDGER) as conn:
        assert conn.execute("SELECT public.ledger_post_pending(10)").fetchone()[0] == {"reversed": 1}


# ── the checker against crafted bad rows (written by the owner, as only a defect could) ──

def test_the_checker_flags_l4_and_l6():
    sid = _creator()
    good, _ = _paid(sid)
    imported, ipid = _paid(sid, provenance="imported")
    _post(good)
    with fixture_db() as conn:  # an entry for an imported donation (L6) and one naming another creator (L4)
        conn.execute("INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, "
                     "amount_minor, amount_inr_paise, provider, account, provider_payment_id, source_version, "
                     "rule_digest, fee_bp, tds_bp) SELECT %s, streamer_id, 'gross_recognized', 'gross', 'INR', "
                     "10000, 10000, 'razorpay', 'primary', %s, 0, md5('x'), 1100, 0 FROM public.donations "
                     "WHERE id = %s",
                     (imported, ipid, imported))
    report = _check()
    assert not report["ok"]
    assert report["invariants"]["L6"]["donations"] == [imported]
    assert imported in report["invariants"]["L4"]["donations"] and good not in report["invariants"]["L4"]["donations"]
    assert report["invariants"]["L5"]["not_applicable"]


# ── concurrency with PAY-15 settle: neither ever waits for the other ────────────

def _open(role: str) -> psycopg.Connection:
    conn = as_role(role)
    conn.execute("SET lock_timeout = '3s'")
    conn.execute("BEGIN")
    return conn


def test_an_open_poster_transaction_never_blocks_pay15_settle():
    did, pid = _paid(_creator())
    poster = _open(LEDGER)
    try:
        assert poster.execute(POST, (did,)).fetchone()[0] == "recognized"  # uncommitted, transaction still open
        ref = _ref("refund")
        _evidence(did, pid, "refund", ref, "processed", 3000)
        with db("hyperchat_app") as app:
            app.execute("SET lock_timeout = '3s'")  # a wait on the poster would raise LockNotAvailable
            assert app.execute("SELECT public.donation_accounting_apply(%s, 3000, NULL, '{}', %s)",
                               (did, [ref])).fetchone()[0] == "evaluation"
        poster.execute("COMMIT")
    finally:
        poster.close()
    assert _post(did) == "reversed"
    _assert_mirrors_pay15(did)


def test_an_open_pay15_settle_never_blocks_the_poster():
    did, pid = _paid(_creator())
    _post(did)
    ref = _ref("refund")
    _evidence(did, pid, "refund", ref, "processed", 3000)
    settle = _open("hyperchat_app")  # holds the accounting state FOR SHARE and the donation FOR UPDATE
    try:
        assert settle.execute("SELECT public.donation_accounting_apply(%s, 3000, NULL, '{}', %s)",
                              (did, [ref])).fetchone()[0] == "evaluation"
        with as_role(LEDGER) as conn:
            conn.execute("SET lock_timeout = '3s'")
            assert conn.execute(POST, (did,)).fetchone()[0] == "unchanged"  # sees only committed PAY-15 state
        settle.execute("COMMIT")
    finally:
        settle.close()
    assert _post(did) == "reversed"
    _assert_mirrors_pay15(did)


def test_posters_racing_settles_converge_exactly_once():
    """Refunds settled one after another while two posters run in a loop: no deadlock, no lock wait, no duplicate,
    and after a final post the ledger is PAY-15's value exactly."""
    did, pid = _paid(_creator(), 1000)
    stop, errors = threading.Event(), []

    def poster():
        try:
            with as_role(LEDGER) as conn:
                conn.execute("SET lock_timeout = '5s'")
                while not stop.is_set():
                    conn.execute(POST, (did,))
        except Exception as exc:  # noqa: BLE001 (reported below)
            errors.append(exc)

    threads = [threading.Thread(target=poster) for _ in range(2)]
    for t in threads:
        t.start()
    try:
        refs = []
        for target in range(5000, 100001, 5000):
            _refund(did, pid, target, refs)
    finally:
        stop.set()
        for t in threads:
            t.join(60)
    assert not errors and not any(t.is_alive() for t in threads)
    _post(did)
    _assert_mirrors_pay15(did)
    assert _check()["ok"]


# ── the Supabase (V1) shadow comparison's V2 read (app.ledger.shadow) ─────────────

def _shadow(sid: str, *payments: str, **tx) -> tuple[dict, dict]:
    """The comparison of one creator against a synthetic V1 that has each payment as an unpaid INR 99.99 donation:
    ({payment: row}, the creator's row), read by hyperchat_readonly."""
    from app.ledger import shadow
    with fixture_db() as conn:
        slug = conn.execute("SELECT streamer_slug FROM public.streamers WHERE id = %s", (sid,)).fetchone()[0]
    v1 = {"creators": [{"id": "c1", "slug": slug, "platform_fee": "11", "status": "active"}],
          "transactions": [{"id": pid, "creator_id": "c1", "razorpay_payment_id": pid, "razorpay_account": "A",
                            "currency": "INR", "amount": "99.99", "net_amount": "88.99", "amount_inr": "99.99",
                            "net_amount_inr": "88.99", "platform_fee": "11", "status": "pending",
                            "refunded_amount": "0.00", **tx} for pid in payments],
          "payouts": [], "payout_payments": [], "payout_deductions": [], "currency_rates": []}
    inputs = shadow.parse_owner_inputs({
        "format": shadow.INPUTS_FORMAT, "l_fee_2": {"creators": []},
        "l_acct_1": {"accounts": [{"label": "A", "key_id": "rzp_live_TESTaaaaaa", "live": True,
                                   "v2_account": "primary"}]}})
    with db("hyperchat_readonly") as conn:
        report = shadow.run(conn, v1, inputs)
    assert len(report["digest"]) == 64
    (period,) = [p for p in report["periods"] if p["creator"] == slug]
    (creator,) = [c for c in report["creators"] if c["creator"] == slug]
    return {d["payment"]: d for d in period["donations"]}, creator


def test_the_shadow_comparison_reads_the_ledger_net_of_reversals_as_the_read_only_role():
    """V2_ROWS on a real ledger: a 99.99 donation refunded to 66.66 is gross 6666 and creator 5933 (the rule on what
    remains); V1 without that refund is a mismatch, and with it the open partial-refund question. An untouched one is
    an exact match."""
    sid = _creator()
    (did, pid), (clean, clean_pid) = (_paid_in(sid, "99.99", "99.99", "INR") for _ in range(2))
    assert _post(did) == _post(clean) == "recognized"
    _refund(did, pid, 3333, [])
    _post(did)
    rows, _ = _shadow(sid, pid, clean_pid)
    assert (rows[clean_pid]["class"], rows[clean_pid]["donation"]) == ("exact_match", clean)
    assert (rows[pid]["class"], rows[pid]["donation"], rows[pid]["reversed"]) == ("mismatch", did,
                                                                                  {"v1": 0, "v2": 3333})
    assert rows[pid]["v2"] == {"gross": 6666, "gross_inr": 6666, "creator": 5933, "creator_inr": 5933}
    rows, creator = _shadow(sid, pid, clean_pid, refunded_amount="33.33")
    assert rows[pid]["reason"] == "partial refund before payout (G5 3.6 item 3)"
    assert (creator["class"], creator["balance_difference_inr_paise"]["unattributed"]) == ("exact_match", 0)


def test_the_shadow_comparison_reads_open_disputes_holds_adjustments_and_instructions():
    """Every fact that stops or changes a V2 payout reaches the comparison through hyperchat_readonly."""
    from tests.payments.test_ledger_payout_db import _adjust, _build
    sid = _creator()
    (did, pid), (other, other_pid) = (_paid_in(sid, "99.99", "99.99", "INR") for _ in range(2))
    assert _post(did) == _post(other) == "recognized"
    rows, creator = _shadow(sid, pid, other_pid)
    assert {r["class"] for r in rows.values()} == {creator["class"]} == {"exact_match"}

    _evidence(did, pid, "dispute", _ref("dispute"), "open", 9999)
    _settle(did)
    rows, _ = _shadow(sid, pid, other_pid)
    assert (rows[pid]["class"], rows[pid]["withheld"]) == ("unclassified", ["chargeback_open"])
    assert rows[other_pid]["class"] == "exact_match"

    with restore_confirmed():
        assert _build(sid)[0] == "instructed"
    assert "V2 payout instruction" in _shadow(sid, pid, other_pid)[1]["reasons"][0]
    assert _adjust(sid, "adjustment", -100, _admin())[0] == "recorded"
    assert "L-ADJ-1" in _shadow(sid, pid, other_pid)[1]["reasons"][0]

    with fixture_db() as conn:
        user = make_user(f"shadow-{secrets.token_hex(4)}{DOMAIN}", role="streamer")
        conn.execute("UPDATE public.streamers SET user_id = %s WHERE id = %s", (user, sid))
        conn.execute("INSERT INTO public.kyc_payout_holds (user_id, reason) VALUES (%s, 'non_pan_kyc')", (user,))
    _, creator = _shadow(sid, pid, other_pid)
    assert (creator["differs"], creator["restrictions"]["v2"]) == (["restriction"], ["kyc: non_pan_kyc"])
