"""M-LB1 (migration 0096) on PostgreSQL: the Stripe ledger poster behind two gates, both default off.

Gate 1 is the owner's append-only switch (ledger_stripe_posting_switch; no row = off, written only by
ledger_set_stripe_posting as the owner). The gated walker ledger_post_stripe_pending_gated returns {"disabled": 0} while it
is off and calls 0083's walker while it is on; hyperchat_ledger_poster may execute the gated walker and nothing more.
Gate 2 is the poster's setting (run_pass(stripe=...)): without it no Stripe SQL runs at all.

The suite shares one database and the switch is append-only for the owner too, so every test that switches ON switches
OFF again in a finally, and "off" is asserted as "the newest row is not enabled". That the migration itself inserts no
row is pinned by database/tests/test_migrations.py (test_0096_round_trip)."""

import contextlib
import threading
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from app.ledger import poster
from tests.agency.test_agency_commission_accrual_db import accrual, seed_rate
from tests.agency.test_agency_commission_rates_db import affiliation
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.integration import db, fixture_db, requires_db
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_db import LEDGER, POSTER, ROLES, _entries, as_role
from tests.payments.test_ledger_stripe_db import _rate, _stripe_paid

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
GATED = "public.ledger_post_stripe_pending_gated(integer)"
SETTER = "public.ledger_set_stripe_posting(boolean, text, text, text)"
UNGATED = "public.ledger_post_stripe_pending(integer)"
WALKERS = {"public.ledger_post_pending(integer)", "public.agency_commission_post_pending(integer)", GATED,
           "public.agency_commission_eligibility_post_pending(integer,bigint)",  # 0105 (F3): the fourth walker
           "public.ledger_fx_shares_pending_gated(integer)",  # 0122: the fifth, off until the owner's own switch
           "public.ledger_held_pending_gated(integer)",  # 0123: the sixth, likewise
           "public.ledger_fx_hold_alert()"}  # 0145: no walker; one fixed alert, at most one an hour
REASON = "authtest: M-LB1 suite switch change"
FOUR = ["creator_entitlement", "gross_recognized", "platform_allocation", "tds_withheld"]


def _set(on: bool, reference: str | None = "authtest-ref", operator: str | None = "authtest-operator",
         reason: str = REASON) -> bool:
    with fixture_db() as conn:  # the owner, as the operator's psql session
        return conn.execute(f"SELECT {SETTER.split('(')[0]}(%s, %s, %s, %s)",
                            (on, operator, reference, reason)).fetchone()[0]


def _enabled() -> bool:
    with fixture_db() as conn:
        row = conn.execute("SELECT enabled FROM public.ledger_stripe_posting_switch ORDER BY id DESC LIMIT 1").fetchone()
    return bool(row and row[0])


@contextlib.contextmanager
def switched_on():
    assert not _enabled()
    _set(True)
    try:
        yield
    finally:
        _set(False)
        assert not _enabled()


def _gated(role: str = POSTER, n: int = 1000) -> dict:
    with (db(role) if role == POSTER else fixture_db()) as conn:
        return conn.execute(f"SELECT {GATED.split('(')[0]}(%s)", (n,)).fetchone()[0]


def _pass(stripe: bool) -> dict:
    with db(POSTER) as conn:
        return poster.run_pass(conn, batch=1000, max_batches=100, stripe=stripe)


def _kinds(did: str) -> list:
    return sorted(r[0] for r in _entries(did))


# ── 1. default state: off ───────────────────────────────────────────────────────

def test_the_switch_is_off_and_the_gated_walker_posts_nothing_even_with_stripe_donations_pending():
    did = _stripe_paid(_creator(), rate_id=_rate())
    assert not _enabled()
    assert _gated() == {"disabled": 0}
    assert _entries(did) == []


# ── 2 and 3. on, idempotent, off again ──────────────────────────────────────────

def test_switched_on_the_gated_walker_posts_0083s_postings_once_and_switched_off_posts_no_more():
    sid = _creator()
    first = _stripe_paid(sid, rate_id=_rate())
    with switched_on():
        counts = _gated()
        assert counts.get("recognized", 0) >= 1 and "disabled" not in counts
        assert _kinds(first) == FOUR
        rows = _entries(first)
        assert _gated().get("recognized", 0) == 0 and _entries(first) == rows  # a re-run is a no-op
    later = _stripe_paid(sid, rate_id=_rate())
    assert _gated() == {"disabled": 0}
    assert _entries(later) == [] and _entries(first) == rows  # posted rows stay untouched


# ── 4. refusals ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("reference", [None, "", "   "])
def test_a_blank_approval_reference_is_refused(reference):
    for on in (True, False):
        with pytest.raises(psycopg.errors.InvalidParameterValue, match="approval reference"):
            _set(on, reference=reference)
    assert not _enabled()


@pytest.mark.parametrize("operator", [None, "", " "])
def test_a_blank_operator_is_refused(operator):
    with pytest.raises(psycopg.errors.InvalidParameterValue, match="operator"):
        _set(True, operator=operator)


def test_switching_on_without_a_stripe_payout_rule_is_refused():
    """0075's seed always holds a stripe rule; remove it inside one owner transaction that is rolled back."""
    with fixture_db() as conn:
        conn.autocommit = False
        try:
            conn.execute("ALTER TABLE public.ledger_payout_rules DISABLE TRIGGER USER")
            conn.execute("DELETE FROM public.ledger_payout_rules WHERE provider = 'stripe'")
            with pytest.raises(psycopg.errors.CheckViolation, match="stripe payout rule"):
                conn.execute(f"SELECT {SETTER.split('(')[0]}(true, 'authtest-operator', 'authtest-ref', %s)",
                             (REASON,))
        finally:
            conn.rollback()
    assert not _enabled()


@pytest.mark.parametrize("role", [r for r in ROLES if r not in ("public", LEDGER)])
def test_no_runtime_role_can_change_the_switch_or_read_it(role):
    with db(role) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(f"SELECT {SETTER.split('(')[0]}(true, 'x', 'y', %s)", (REASON,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT 1 FROM public.ledger_stripe_posting_switch")
    assert not _enabled()


def test_hyperchat_ledger_cannot_change_the_switch_or_run_the_gated_walker():
    with as_role(LEDGER) as conn:
        for sql in (f"SELECT {SETTER.split('(')[0]}(true, 'x', 'y', '{REASON}')", f"SELECT {GATED.split('(')[0]}(1)"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)


@pytest.mark.parametrize("sql", [
    "SELECT public.ledger_post_stripe_pending(1)",
    "SELECT public.ledger_post_stripe_donation(gen_random_uuid())",
    f"SELECT public.ledger_set_stripe_posting(true, 'x', 'y', '{REASON}')",
    "SELECT 1 FROM public.ledger_stripe_posting_switch",
])
def test_the_poster_cannot_call_the_ungated_walker_or_the_writer(sql):
    with db(POSTER) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(sql)


@pytest.mark.parametrize("sql", ["UPDATE public.ledger_stripe_posting_switch SET enabled = true",
                                 "DELETE FROM public.ledger_stripe_posting_switch",
                                 "TRUNCATE public.ledger_stripe_posting_switch"])
def test_the_switch_is_append_only_for_the_owner_too(sql):
    _set(False)  # at least one row, so a row trigger has something to refuse
    with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
        conn.execute(sql)
    assert not _enabled()


# ── 5. least privilege (L-R1) ───────────────────────────────────────────────────

def test_the_poster_executes_exactly_the_three_walkers():
    with fixture_db() as conn:
        held = {r[0] for r in conn.execute(
            "SELECT p.oid::regprocedure::text FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace "
            "AND has_function_privilege(%s, p.oid, 'EXECUTE') AND NOT has_function_privilege('public', p.oid, 'EXECUTE')",
            (POSTER,))}
    assert held == {w.removeprefix("public.") for w in WALKERS}  # regprocedure text omits a search_path schema


def test_no_role_in_the_cluster_but_the_owner_and_the_poster_reaches_the_new_functions():
    with fixture_db() as conn:
        rows = conn.execute(
            "SELECT a.rolname, has_function_privilege(a.oid, %s, 'EXECUTE'), has_function_privilege(a.oid, %s, 'EXECUTE'), "
            "has_function_privilege(a.oid, %s, 'EXECUTE'), has_table_privilege(a.oid, 'public.ledger_stripe_posting_switch', "
            "'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER') FROM pg_roles a "
            "WHERE NOT a.rolsuper AND a.rolname NOT LIKE 'pg\\_%%' AND a.rolname <> 'hyperchat_owner'",
            (SETTER, GATED, UNGATED)).fetchall()
        public = conn.execute("SELECT has_function_privilege('public', %s, 'EXECUTE') "
                              "OR has_function_privilege('public', %s, 'EXECUTE')", (SETTER, GATED)).fetchone()[0]
    assert {"hyperchat_app", POSTER, LEDGER} <= {r[0] for r in rows}
    for name, setter, gated, ungated, table in rows:
        assert (setter, gated, ungated, table) == (False, name == POSTER, name == LEDGER, False), name
    assert public is False


def test_both_definers_pin_the_secure_search_path():
    with fixture_db() as conn:
        rows = conn.execute("SELECT prosecdef, proconfig FROM pg_proc WHERE oid IN (%s::regprocedure, %s::regprocedure)",
                            (SETTER, GATED)).fetchall()
    assert rows == [(True, ["search_path=pg_catalog, pg_temp"])] * 2


# ── 6. the poster process (gate 2) ──────────────────────────────────────────────

def test_without_the_setting_the_poster_runs_no_stripe_step_even_with_the_switch_on():
    did = _stripe_paid(_creator(), rate_id=_rate())
    with switched_on():
        out = _pass(stripe=False)
        assert "stripe" not in out and _entries(did) == []
    with switched_on():  # the same donation is posted the moment gate 2 is also open
        assert _pass(stripe=True)["stripe"]["posted"] >= 1
        assert _kinds(did) == FOUR


def test_with_the_setting_and_the_switch_off_the_stripe_step_reports_disabled_and_posts_nothing():
    did = _stripe_paid(_creator(), rate_id=_rate())
    out = _pass(stripe=True)
    assert list(out) == ["ledger", "stripe", "agency_commission"]
    assert out["stripe"] == {"posted": 0, "batches": 1, "last": {"disabled": 0}}
    assert _entries(did) == []


def test_with_both_gates_open_a_stripe_donation_and_its_commission_post_in_one_pass(portal):  # noqa: F811
    """Commission reads gross_recognized rows of any provider, so the Stripe step runs before it: an agency creator's
    Stripe donation is recognized AND accrues its commission in the same pass."""
    aff, streamer = affiliation(portal, "mlb1-acc")
    seed_rate(aff, 1100, datetime.now(UTC) - timedelta(days=1))
    did = _stripe_paid(streamer, "0.50", rate_id=_rate("89.074"))
    with switched_on():
        out = _pass(stripe=True)
        assert out["stripe"]["posted"] >= 1 and out["agency_commission"]["posted"] >= 1
        assert accrual(did) is not None
        again = _pass(stripe=True)
        assert again["stripe"]["posted"] == 0 and again["agency_commission"]["posted"] == 0


# ── 7. concurrency: two passes at once post each donation once ──────────────────

def test_two_concurrent_passes_post_each_stripe_donation_once():
    """The poster role has CONNECTION LIMIT 1, so the second pass runs as the owner through the same gated walker;
    0083's advisory lock and exactly-once keys serialise them."""
    sid = _creator()
    dids = [_stripe_paid(sid, rate_id=_rate()) for _ in range(5)]
    start, errors = threading.Barrier(2), []

    def run(role):
        try:
            start.wait(timeout=10)
            for _ in range(3):
                _gated(role, n=2)
        except Exception as exc:  # noqa: BLE001 (re-raised below, in the test's thread)
            errors.append(exc)

    with switched_on():
        threads = [threading.Thread(target=run, args=(role,)) for role in (POSTER, "owner")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        _gated()  # drain whatever the bounded passes left
    assert errors == []
    for did in dids:
        assert _kinds(did) == FOUR, did


# ── 8. the owner's requirement: ONE control alone can never post (a, b); both post, once (c) ──

SWITCH_COLUMNS = "id, enabled, changed_at, changed_by, operator, approval_reference, reason"


@contextlib.contextmanager
def _no_switch_row():
    """The deployed state: an empty switch table. The suite shares the database and the table is append-only, so the
    rows are set aside (trigger off, as the owner) and restored with their ids afterwards; every suite test leaves the
    switch off, so the restored newest row is off too."""
    with fixture_db() as conn, conn.transaction():
        rows = conn.execute(f"SELECT {SWITCH_COLUMNS} FROM public.ledger_stripe_posting_switch ORDER BY id").fetchall()
        conn.execute("ALTER TABLE public.ledger_stripe_posting_switch DISABLE TRIGGER USER")
        conn.execute("DELETE FROM public.ledger_stripe_posting_switch")
        conn.execute("ALTER TABLE public.ledger_stripe_posting_switch ENABLE TRIGGER USER")
    try:
        yield
    finally:
        with fixture_db() as conn, conn.transaction():
            for row in rows:
                conn.execute(f"INSERT INTO public.ledger_stripe_posting_switch ({SWITCH_COLUMNS}) OVERRIDING SYSTEM "
                             "VALUE VALUES (%s, %s, %s, %s, %s, %s, %s)", row)
        assert not _enabled()


class _Recorder:
    """The poster's connection, recording every statement the pass sends."""

    def __init__(self, conn):
        self.conn, self.sql = conn, []
        self.autocommit = conn.autocommit

    def execute(self, sql, params=None):
        self.sql.append(sql)
        return self.conn.execute(sql, params)


@pytest.mark.parametrize("switch", ["no_row", "explicit_off_row"])
def test_one_control_a_setting_true_with_the_switch_off_posts_no_stripe_entry(switch):
    """(a) Gate 2 open (the setting True: the poster runs the Stripe step) and gate 1 closed, both ways it can be: no
    switch row at all (the deployed state) and an explicit OFF row. The gated walker returns disabled and a Stripe
    donation that is pending gets no ledger entry."""
    did = _stripe_paid(_creator(), rate_id=_rate())
    with contextlib.ExitStack() as stack:
        if switch == "no_row":
            stack.enter_context(_no_switch_row())
            with fixture_db() as conn:
                assert conn.execute("SELECT count(*) FROM public.ledger_stripe_posting_switch").fetchone()[0] == 0
        else:
            _set(False)
            with fixture_db() as conn:
                assert conn.execute("SELECT enabled FROM public.ledger_stripe_posting_switch ORDER BY id DESC "
                                    "LIMIT 1").fetchone()[0] is False
        out = _pass(stripe=True)
        assert out["stripe"] == {"posted": 0, "batches": 1, "last": {"disabled": 0}}
        assert _gated() == {"disabled": 0}
        assert _entries(did) == []


def test_one_control_b_switch_on_with_the_setting_false_runs_no_stripe_sql_and_posts_no_stripe_entry():
    """(b) Gate 1 open (the owner's switch ON) and gate 2 closed (the setting False): poster.py runs no Stripe step and
    sends no Stripe walker SQL, so a pending Stripe donation gets no ledger entry."""
    did = _stripe_paid(_creator(), rate_id=_rate())
    with switched_on():
        assert _enabled()
        with db(POSTER) as conn:
            recorder = _Recorder(conn)
            out = poster.run_pass(recorder, batch=1000, max_batches=100, stripe=False)
        assert list(out) == ["ledger", "agency_commission"]
        assert recorder.sql and not [s for s in recorder.sql if "stripe" in s.lower()], recorder.sql
        assert _entries(did) == []


def test_one_control_c_both_controls_on_post_the_stripe_donation_once():
    """(c) Both gates open: the pass posts the pending Stripe donation's four entries; a second pass posts nothing
    more and leaves them untouched."""
    did = _stripe_paid(_creator(), rate_id=_rate())
    with switched_on():
        first = _pass(stripe=True)
        assert first["stripe"]["posted"] >= 1 and "disabled" not in first["stripe"]["last"]
        assert _kinds(did) == FOUR
        rows = _entries(did)
        again = _pass(stripe=True)
        assert again["stripe"]["posted"] == 0 and _entries(did) == rows
