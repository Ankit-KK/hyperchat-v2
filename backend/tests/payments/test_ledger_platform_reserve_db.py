"""Platform reserve records (migration 0101; owner decision A8 C): what HyperChat sets aside of its own money.

RECORDS ONLY: nothing is paid or moved, and no creator, agency or payout figure reads them. The limits ship empty, so
every movement is refused until the owner sets them. One approval is one movement; one evidence file may support
several. Every row here is TEST-ONLY, written as the owner through the functions and removed after each test."""

import random
import secrets
import threading
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from tests.agency.test_agency_commission_accrual_db import accrual, accrue, recognized, seed_rate
from tests.agency.test_agency_commission_rates_db import affiliation
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.integration import DOMAIN, fixture_db, make_user, requires_db
from tests.payments.test_ledger_db import ROLES as LEDGER_ROLES, TABLE_PRIVS

pytestmark = requires_db
TABLES = ("ledger_platform_reserve_movements", "ledger_platform_reserve_limits")
RECORD = "SELECT * FROM public.ledger_platform_reserve_record(%s, %s, %s, %s, %s, %s)"
LIMITS_SET = "SELECT public.ledger_platform_reserve_limits_set(%s, %s, %s, %s, %s)"
FUNCTIONS = ("public.ledger_platform_reserve_record(text, bigint, text, text, text, text)",
             "public.ledger_platform_reserve_limits_set(bigint, bigint, bigint, timestamp with time zone, text)",
             "public.ledger_platform_reserve_position(timestamp with time zone)")
ROLES = (*LEDGER_ROLES, "hyperchat_settle")
SHA = "a" * 64
REASON = "test: a reserve movement"
KINDS = ("fund", "release", "adjust")


@pytest.fixture(autouse=True)
def _clean():
    yield
    with fixture_db() as conn, conn.transaction():
        for t in TABLES:
            conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER {t}_append_only")
            conn.execute(f"DELETE FROM public.{t}")
            conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER {t}_append_only")


def _limits(low: int = 0, high: int = 1_000_000, movement: int = 1_000_000, at=None) -> int:
    with fixture_db() as conn:
        return conn.execute(LIMITS_SET, (low, high, movement, at, "test: the reserve limits")).fetchone()[0]


def _record(kind: str, amount, approval: str | None = None, *, reason=REASON, evidence="bank statement 1", sha=SHA,
            conn=None) -> tuple:
    args = (kind, amount, reason, evidence, sha, approval or "approval-" + secrets.token_hex(6))
    if conn is not None:
        return conn.execute(RECORD, args).fetchone()
    with fixture_db() as own:
        return own.execute(RECORD, args).fetchone()


def _rows() -> list[tuple]:
    with fixture_db() as conn:
        return conn.execute("SELECT kind, amount_inr_paise, balance_after_inr_paise, approval_ref FROM "
                            "public.ledger_platform_reserve_movements ORDER BY id").fetchall()


def _position(at: str = "clock_timestamp()") -> dict:
    with fixture_db() as conn:
        cur = conn.execute(f"SELECT * FROM public.ledger_platform_reserve_position({at})")
        return dict(zip([c.name for c in cur.description], cur.fetchone()))


# ── grants and append-only ──────────────────────────────────────────────────────

def test_only_the_owner_writes_or_executes_and_only_readonly_reads():
    with fixture_db() as conn:
        for role in ROLES:
            for table in TABLES:
                for priv in TABLE_PRIVS:
                    held = conn.execute("SELECT has_table_privilege(%s, %s, %s)",
                                        (role, f"public.{table}", priv)).fetchone()[0]
                    assert held == (role == "hyperchat_readonly" and priv == "SELECT"), (role, table, priv)
            for fn in FUNCTIONS:
                assert not conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, fn)).fetchone()[0]


def test_the_rows_are_append_only_for_the_owner_too():
    _limits()
    assert _record("fund", 100)[0] == "recorded"
    for table, column in zip(TABLES, ("amount_inr_paise", "max_balance_inr_paise")):
        for sql in (f"UPDATE public.{table} SET {column} = 1", f"DELETE FROM public.{table}",
                    f"TRUNCATE public.{table} CASCADE"):
            with fixture_db() as conn, pytest.raises(psycopg.Error, match="append-only"):
                conn.execute(sql)
    assert len(_rows()) == 1


# ── the limits ──────────────────────────────────────────────────────────────────

def test_the_limits_ship_empty_and_every_movement_is_refused_until_the_owner_sets_them():
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*) FROM public.ledger_platform_reserve_limits").fetchone()[0] == 0
    for kind, amount in (("fund", 1), ("release", -1), ("adjust", 1), ("adjust", -1)):
        assert _record(kind, amount) == ("limits_unset", None, None)
    assert _rows() == []
    assert _position() == {
        "o_balance_inr_paise": 0, "o_below_min": None, "o_limits_id": None, "o_min_balance_inr_paise": None,
        "o_max_balance_inr_paise": None, "o_max_movement_inr_paise": None, "o_funded_inr_paise": 0,
        "o_released_inr_paise": 0, "o_adjusted_inr_paise": 0}


def test_limits_of_a_later_date_are_not_in_force_yet():
    with fixture_db() as conn:
        later = conn.execute("SELECT now() + interval '1 day'").fetchone()[0]
    _limits(at=later)
    assert _record("fund", 1)[0] == "limits_unset"


@pytest.mark.parametrize("values,error", [
    ((-1, 10, 10, None, REASON), psycopg.errors.CheckViolation),
    ((10, 9, 10, None, REASON), psycopg.errors.CheckViolation),
    ((0, 10, 0, None, REASON), psycopg.errors.CheckViolation),
    ((0, 10, 10, None, "short"), psycopg.errors.CheckViolation),
    ((0, 10, 10, "2026-01-01T00:00:00Z", REASON), psycopg.errors.CheckViolation),  # never in the past
    ((0, 10, None, None, REASON), psycopg.errors.NotNullViolation),
    ((0, 10, 10, None, None), psycopg.errors.NotNullViolation),
])
def test_bad_limits_are_refused(values, error):
    with fixture_db() as conn, pytest.raises(error):
        conn.execute(LIMITS_SET, values)


def test_each_limit_holds_to_the_paisa():
    _limits(low=50, high=300, movement=200)
    assert _record("fund", 201)[0] == "over_movement_limit"
    assert _record("fund", 200)[::2] == ("recorded", 200)
    assert _record("fund", 101)[0] == "above_max"
    assert _record("adjust", 101)[0] == "above_max"
    assert _record("fund", 100)[::2] == ("recorded", 300)
    assert _record("release", -201)[0] == "over_movement_limit"
    assert _record("release", -200)[::2] == ("recorded", 100)
    assert _record("release", -101)[0] == "insufficient"
    assert _record("adjust", -101)[0] == "insufficient"
    assert _position()["o_below_min"] is False
    assert _record("release", -100)[::2] == ("recorded", 0)  # below the minimum: allowed, and shown
    assert _position()["o_below_min"] is True
    for huge in (2**63 - 1, -(2**63)):  # an answer, not an overflow
        assert _record("adjust", huge)[0] == "over_movement_limit"
    assert len(_rows()) == 4


def test_money_can_leave_while_the_balance_is_above_a_lowered_maximum():
    _limits(high=500)
    assert _record("fund", 500)[0] == "recorded"
    _limits(high=100)
    assert _record("fund", 1)[0] == "above_max"
    assert _record("release", -50)[::2] == ("recorded", 450)


# ── the request ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("changed", [
    {"kind": None}, {"kind": "payout"}, {"amount": None}, {"amount": 0}, {"amount": -5},
    {"kind": "release", "amount": 5}, {"reason": None}, {"reason": "too short"}, {"reason": "x" * 501},
    {"reason": " " * 20}, {"evidence": None}, {"evidence": " \n"}, {"evidence": "x" * 501}, {"sha": None},
    {"sha": "a" * 63}, {"sha": "g" * 64}, {"approval": None}, {"approval": " \t "}, {"approval": "x" * 501}])
def test_a_malformed_request_is_refused_and_nothing_is_written(changed):
    _limits()
    values = {"kind": "fund", "amount": 5, "reason": REASON, "evidence": "e", "sha": SHA, "approval": "A-1"} | changed
    with fixture_db() as conn:
        assert conn.execute(RECORD, tuple(values.values())).fetchone() == ("bad_request", None, None)
    assert _rows() == []


def test_a_repeatable_read_caller_is_refused():
    """Its snapshot predates the wait for the lock, so it could spend a balance that is already gone."""
    _limits()
    with fixture_db() as conn:
        conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
        with pytest.raises(psycopg.errors.InvalidTransactionState):
            _record("fund", 5, conn=conn)
    assert _rows() == []


# ── one approval, one movement ──────────────────────────────────────────────────

def test_the_same_approval_with_the_same_values_is_already_recorded_even_after_the_limits_changed():
    _limits()
    first = _record("fund", 900, "OWNER-1")
    assert first[0] == "recorded"
    _limits(high=10, movement=1)  # the same request would now break both limits
    again = _record("fund", 900, " OWNER-1\n", sha=SHA.upper())  # blanks and hex case are not a different approval
    assert again == ("already_recorded", *first[1:])
    assert len(_rows()) == 1


@pytest.mark.parametrize("changed", [
    {"kind": "adjust"}, {"amount": 901}, {"reason": REASON + "!"}, {"evidence": "bank statement 2"}, {"sha": "b" * 64}])
def test_the_same_approval_with_any_different_value_is_a_conflict(changed):
    _limits()
    movement = _record("fund", 900, "OWNER-1")[1]
    values = {"kind": "fund", "amount": 900, "reason": REASON, "evidence": "bank statement 1", "sha": SHA} | changed
    with fixture_db() as conn:
        assert conn.execute(RECORD, (*values.values(), "OWNER-1")).fetchone() == ("approval_conflict", movement, 900)
    assert _rows() == [("fund", 900, 900, "OWNER-1")]


def test_one_evidence_file_supports_two_approved_movements():
    _limits()
    assert _record("fund", 900, "OWNER-1")[0] == "recorded"
    assert _record("release", -400, "OWNER-2")[::2] == ("recorded", 500)  # the same reference and SHA-256
    with fixture_db() as conn:
        assert conn.execute("SELECT count(*), count(DISTINCT evidence_sha256), count(DISTINCT approval_ref) FROM "
                            "public.ledger_platform_reserve_movements").fetchone() == (2, 1, 2)


def _race(*calls) -> list[tuple]:
    """The first call holds its transaction open until the second one waits for the lock."""
    out: list = [None, None]
    with fixture_db() as first, first.transaction():
        out[0] = _record(*calls[0], conn=first)

        def second():
            out[1] = _record(*calls[1])

        thread = threading.Thread(target=second, daemon=True)
        thread.start()
        with fixture_db() as watch:
            for _ in range(200):
                if watch.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = 1919251318 "
                                 "AND NOT granted").fetchone()[0]:
                    break
                thread.join(0.05)
            else:
                pytest.fail("the second call did not wait for the lock")
    thread.join(10)
    assert out[1] is not None
    return out


def test_two_releases_at_once_never_take_the_balance_below_zero():
    _limits()
    _record("fund", 100)
    assert [r[0] for r in _race(("release", -60, "R-1"), ("release", -60, "R-2"))] == ["recorded", "insufficient"]
    assert _position()["o_balance_inr_paise"] == 40


def test_the_same_approval_from_two_connections_at_once_is_one_movement():
    _limits()
    assert [r[0] for r in _race(("fund", 60, "SAME"), ("fund", 60, "SAME"))] == ["recorded", "already_recorded"]
    assert _rows() == [("fund", 60, 60, "SAME")]


# ── the balance ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("seed", range(5))
def test_the_balance_is_always_the_sum_of_the_movements(seed):
    """Generated sequences against a plain model of the rules."""
    rng, high, largest = random.Random(seed), 1000, 400
    _limits(low=100, high=high, movement=largest)
    model = []
    with fixture_db() as conn:
        for i in range(60):
            kind = rng.choice(KINDS)
            size = rng.randint(1, 450)
            amount = {"fund": size, "release": -size, "adjust": rng.choice((-size, size))}[kind]
            after = sum(a for _, a in model) + amount
            expected = ("over_movement_limit" if size > largest else "insufficient" if after < 0 else
                        "above_max" if amount > 0 and after > high else "recorded")
            got = _record(kind, amount, f"seq-{seed}-{i}", conn=conn)
            assert got[0] == expected and (expected != "recorded" or got[2] == after), (i, kind, amount)
            if expected == "recorded":
                model.append((kind, amount))
    assert [r[:2] for r in _rows()] == model and len(model) > 10
    position = _position()
    totals = [sum(a for k, a in model if k == kind) for kind in KINDS]
    assert [position[f"o_{n}_inr_paise"] for n in ("funded", "released", "adjusted")] == totals
    assert position["o_balance_inr_paise"] == sum(totals)
    assert position["o_below_min"] == (sum(totals) < 100)
    assert _position("clock_timestamp() - interval '1 hour'")["o_balance_inr_paise"] == 0  # as of an earlier time


# ── isolation ───────────────────────────────────────────────────────────────────

def test_nothing_else_in_the_database_reads_the_reserve():
    """No function, view, rule or foreign key outside the family: no payout, creator or agency figure can use it."""
    with fixture_db() as conn:
        readers = conn.execute("SELECT proname FROM pg_proc WHERE pronamespace = 'public'::regnamespace "
                               "AND prosrc LIKE '%platform_reserve%' ORDER BY 1").fetchall()
        assert [r[0] for r in readers] == ["ledger_platform_reserve_limits_set", "ledger_platform_reserve_position",
                                           "ledger_platform_reserve_record"]
        oids = "('public.ledger_platform_reserve_movements'::regclass, 'public.ledger_platform_reserve_limits'::regclass)"
        assert conn.execute(f"SELECT count(*) FROM pg_depend WHERE classid = 'pg_rewrite'::regclass AND refobjid IN {oids}"
                            ).fetchone()[0] == 0
        assert conn.execute(f"SELECT count(*) FROM pg_constraint WHERE contype = 'f' AND confrelid IN {oids} "
                            f"AND conrelid NOT IN {oids}").fetchone()[0] == 0


@pytest.mark.usefixtures("accounting_active")
def test_payout_creator_and_agency_figures_are_the_same_before_and_after_movements(portal):  # noqa: F811
    aff, sid = affiliation(portal, "resv-iso")
    seed_rate(aff, 1100, datetime.now(UTC) - timedelta(days=1))
    did, _ = recognized(sid, "100.00")
    assert accrue(did) == "on_hold"  # every accrual is held until G7
    root = make_user(f"resv-root-{uuid.uuid4().hex[:8]}{DOMAIN}", role="admin")

    def figures() -> list:
        with fixture_db() as conn, conn.transaction():
            at = conn.execute("SELECT now()").fetchone()[0]
            summary = conn.execute("SELECT o_data FROM public.ledger_admin_summary(%s, %s)", (root, sid)).fetchone()[0]
            summary.pop("as_of")
            return [conn.execute("SELECT * FROM public.ledger_payout_figures(%s, %s)", (sid, at)).fetchall(), summary,
                    conn.execute("SELECT public.agency_commission_held(a.agency_id)::text, public.agency_commission_net_minor(%s), "
                                 "(SELECT array_agg(m::text ORDER BY m::text) FROM "
                                 "public.agency_commission_margins(a.agency_id) m) FROM public.agency_affiliations a "
                                 "WHERE a.id = %s", (did, aff)).fetchone(), accrual(did),
                    conn.execute("SELECT md5(COALESCE(string_agg(t::text, ',' ORDER BY t.id), '')) FROM "
                                 "public.ledger_entries t WHERE streamer_id = %s", (sid,)).fetchone()]

    before = figures()
    assert before[1]["balance_inr_paise"] > 0 and before[2][1] > 0  # a creator balance and an agency commission
    _limits()
    for kind, amount in (("fund", 5000), ("release", -1000), ("adjust", -7)):
        assert _record(kind, amount)[0] == "recorded"
    assert figures() == before
