"""A payout batch of 500 creators on PostgreSQL: how long each step holds the payout lock. A webhook that records a payment
waits for that lock, and the provider expects an answer within 5 seconds (docs/operations/lost-payment-webhooks.md).

Two creators are made with the real functions: 20 donations, two exported payouts, one of them with a fixed amount. Their rows
are then copied in bulk by the schema owner, with new ids. The batch that is measured is built by the real functions. All in a
database of its own, dropped afterwards."""

import time

import psycopg
import pytest

from tests import integration
from tests.integration import fixture_db, requires_db
from tests.payments.owner_records import reserve
from tests.payments.test_creator_debt_records_db import owner  # noqa: F401 (the fixture)
from tests.payments.test_ledger_db import LEDGER, as_role
from tests.payments.test_ledger_payout_db import BUILD
from tests.payments.test_payout_batches_db import (  # noqa: F401 (api, policy: the fixtures)
    B, GRANT, _admin_session, _build, _close, _creator, _digest, _earn, _export_event, _lines, _monitor_ran, _now, api,
    ceremony, policy)

LIMIT = 5.0  # seconds, for each step
CREATORS, MANY = 500, 2000  # one creator has MANY donations, every other one 20
STEP = 10_000_000  # from a row's number to the number of its first copy
CLOSE_LIMIT = "60s"  # the login role of the ledger has this limit (deploy/postgres/roles.sql)
SID, NEW = "x.streamer_id::text", "md5(n || ':' || {0})::uuid"


@pytest.fixture(autouse=True)
def own_database(monkeypatch, scratch_db, verify_db):
    """Everything here, the API included, uses a fresh copy of the migrated database. Nothing has to be cleaned up in it."""
    monkeypatch.setattr(integration, "TARGET", f"{verify_db}:{integration.target()[1]}")
    monkeypatch.setattr("tests.conftest.cleanup_synthetic_rows", lambda: None)


pytestmark = [requires_db, pytest.mark.usefixtures("own_database", "env", "accounting_active")]


def _copy(conn, table: str, where: str, first: int, last: int, **changes) -> int:
    """Rows of the table once for each n from first to last, with these columns changed (SQL over x, the row, and n)."""
    pairs = ", ".join(f"'{column}', {sql}" for column, sql in changes.items())
    conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER USER")
    rows = conn.execute(
        f"INSERT INTO public.{table} OVERRIDING SYSTEM VALUE SELECT r.* FROM public.{table} x "
        f"CROSS JOIN generate_series({first}, {last}) n CROSS JOIN LATERAL "
        f"jsonb_populate_record(NULL::public.{table}, to_jsonb(x) || jsonb_build_object({pairs})) r WHERE {where}").rowcount
    conn.execute(f"ALTER TABLE public.{table} ENABLE TRIGGER USER")
    return rows


def _copy_creators(conn, models: list[str], first: int, last: int) -> None:
    mine = "x.streamer_id = ANY ('{%s}'::uuid[])" % ",".join(models)
    creators = (f"FROM public.streamers x CROSS JOIN generate_series({first}, {last}) n WHERE "
                + mine.replace("x.streamer_id", "x.id"))
    sid, uid = NEW.format("x.id::text"), NEW.format("x.user_id::text")
    conn.execute(f"INSERT INTO public.users (id, email, role) SELECT {uid}, 'volume-' || n || '-' || x.id || "
                 f"'{integration.DOMAIN}', 'streamer' {creators}")
    conn.execute("INSERT INTO public.streamers (id, streamer_slug, streamer_name, user_id, status, kyc_track, "
                 f"kyc_baseline_owner_id) SELECT {sid}, '{integration.SLUG_PREFIX}vol-' || n || '-' || left(x.id::text, 8), "
                 f"'Volume', {uid}, 'active', 'legacy', {uid} {creators}")
    of = {"streamer_id": NEW.format(SID)}
    number = f"x.id + n * {STEP}::bigint"
    instruction = f"x.instruction_id + n * {STEP}::bigint"
    payouts = f"x.instruction_id IN (SELECT x.id FROM public.ledger_payout_instructions x WHERE {mine})"
    _copy(conn, "payout_accounts", mine, first, last, id=NEW.format("x.id::text"), user_id=NEW.format("x.user_id::text"), **of)
    _copy_donations(conn, mine, first, last, **of)
    _copy(conn, "ledger_creator_reserve_events", mine, first, last, id=number, entry_no=f"x.entry_no + n * {STEP}::bigint",
          previous_sha256="repeat('0', 64)", grant_id="gen_random_uuid()", **of)
    _copy(conn, "ledger_payout_instructions", mine, first, last, id=number, **of)
    _copy(conn, "ledger_payout_instruction_shares", payouts, first, last, instruction_id=instruction,
          item_id=NEW.format("x.item_id"))
    _copy(conn, "ledger_payout_instruction_donations", payouts, first, last, instruction_id=instruction,
          donation_id=NEW.format("x.donation_id::text"))
    _copy(conn, "ledger_payout_batch_lines", payouts, first, last, instruction_id=instruction,
          payout_account_id=NEW.format("x.payout_account_id::text"), **of)


def _copy_donations(conn, where: str, first: int, last: int, **of) -> None:
    payment = "'pay_TESTvol' || md5(n || ':' || {0})"
    _copy(conn, "donations", where, first, last, id=NEW.format("x.id::text"),
          order_id=f"'{integration.SLUG_PREFIX}vol' || md5(n || ':' || x.id)",
          provider_order_id="'order_TESTvol' || md5(n || ':' || x.id)", provider_payment_id=payment.format("x.id"), **of)
    _copy(conn, "ledger_entries", where.replace("x.id", "x.donation_id"), first, last, id=f"x.id + n * {STEP}::bigint",
          donation_id=NEW.format("x.donation_id::text"), provider_payment_id=payment.format("x.donation_id"), **of)


def _models(uid: str) -> tuple[list[str], str]:
    """(a creator without and one with a fixed amount, a donation of the first that is not paid yet)."""
    plain, fixed = _creator()[0], _creator()[0]
    for donations in (10, 5):
        for sid in (plain, fixed):
            for _ in range(donations):
                _earn(sid)
        if donations == 10:
            assert reserve(uid, fixed, kind="amount", rate_bp=None, amount_inr_paise=4000)["result"] == "recorded"
        as_of = _now()
        for sid in (plain, fixed):
            assert _build(sid, as_of)[0] == "instructed"
        result, batch = _close(as_of)
        assert result == "closed" and all(line[1] is None for line in _lines(batch).values())
        _export_event(batch)
    for sid in (plain, fixed):
        for _ in range(5):
            _earn(sid)
    with fixture_db() as conn:
        newest, = conn.execute("SELECT id::text FROM public.donations WHERE streamer_id = %s ORDER BY created_at DESC LIMIT 1",
                               (plain,)).fetchone()
    return [plain, fixed], newest


def _fill(uid: str, outside: bool) -> list[str]:
    """The creators of the batch. `outside`: as many ledger rows again, of creators who are not in it."""
    models, newest = _models(uid)
    copies = CREATORS // 2 - 1
    with fixture_db() as conn, conn.transaction():
        _copy_creators(conn, models, 1, copies)
        if outside:  # before the first one gets its many donations
            _copy_creators(conn, models, copies + 1, 2 * copies + 1)
        one = f"x.id = '{newest}'"
        _copy_donations(conn, one, STEP + 1, STEP + MANY - 20)
        if outside:
            other, = conn.execute("SELECT md5(%s || ':' || %s)", (copies + 1, models[0])).fetchone()
            _copy_donations(conn, one, 2 * STEP + 1, 2 * STEP + MANY - 20, streamer_id=f"'{other}'::uuid")
        for table in ("ledger_entries", "ledger_payout_instructions", "ledger_creator_reserve_events"):
            conn.execute("SELECT setval(pg_get_serial_sequence(%s, 'id'), (SELECT max(id) FROM public." + table + "))",
                         (f"public.{table}",))
        batch = [r[0] for r in conn.execute(
            "SELECT %(m)s::text UNION ALL SELECT md5(n || ':' || %(m)s)::uuid::text FROM generate_series(1, %(n)s) n "
            "UNION ALL SELECT %(f)s::text UNION ALL SELECT md5(n || ':' || %(f)s)::uuid::text FROM generate_series(1, %(n)s) n",
            {"m": models[0], "f": models[1], "n": copies})]
        amounts = conn.execute("SELECT count(DISTINCT streamer_id) FROM public.ledger_creator_reserve_events WHERE "
                               "streamer_id = ANY (%s::uuid[])", (batch,)).fetchone()[0]
        rows, donations, creators = conn.execute(
            "SELECT count(*), count(DISTINCT donation_id), count(DISTINCT streamer_id) FROM public.ledger_entries").fetchone()
    times = 2 if outside else 1
    assert len(set(batch)) == CREATORS and amounts == CREATORS // 2
    assert creators == CREATORS * times and donations == ((CREATORS - 1) * 20 + MANY) * times and rows >= 4 * donations
    with fixture_db() as conn:  # as the server does by itself after that many new rows
        for table in ("ledger_entries", "donations", "streamers", "users", "payout_accounts", "ledger_payout_instructions",
                      "ledger_payout_instruction_shares", "ledger_payout_instruction_donations", "ledger_payout_batch_lines",
                      "ledger_creator_reserve_events"):
            conn.execute(f"ANALYZE public.{table}")
    return batch


class Figures:
    """What was measured. A step that is cancelled or refused is written down as well, and those after it do not run."""

    def __init__(self, record):
        self.lines, self.over, self.record = [], [], record

    def note(self, name: str, value: str) -> None:
        self.lines.append(f"{name}: {value}")
        self.record(name, value)

    def step(self, name: str, act, want) -> bool:
        started = time.perf_counter()
        try:
            answer = act()
        except Exception as exc:  # noqa: BLE001 (its time limit, seen through the API as well)
            answer = type(exc).__name__
        seconds = time.perf_counter() - started
        self.note(name, f"{seconds:.2f} s, {answer}")
        if answer != want or seconds > LIMIT:
            self.over.append(name)
        return answer == want

    def part(self, name: str, sql: str, args: tuple) -> None:
        """Not a step: what one part costs, and how often it reads the whole ledger."""
        passes = "SELECT pg_stat_get_xact_numscans('public.ledger_entries'::regclass)"
        with fixture_db() as conn, conn.transaction():
            conn.execute("SET LOCAL statement_timeout = '30s'")
            before, started = conn.execute(passes).fetchone()[0], time.perf_counter()
            try:
                answer = conn.execute(sql, args).fetchone()[0]
            except psycopg.errors.QueryCanceled:
                self.note(name, "cancelled after 30 s")
                raise psycopg.Rollback from None
            seconds = time.perf_counter() - started
            self.note(name, f"{seconds:.3f} s, {answer}, {conn.execute(passes).fetchone()[0] - before} whole reads of the ledger")


@pytest.mark.parametrize("outside", [False, True], ids=["the batch alone", "as many rows again outside it"])
def test_each_step_of_a_batch_of_500_creators_holds_the_payout_lock_for_at_most_5_seconds(
        api, owner, policy, record_property, outside):  # noqa: F811
    figures = Figures(record_property)
    _monitor_ran()
    started = time.perf_counter()
    batch_of = _fill(owner, outside)
    figures.note("test data", f"{time.perf_counter() - started:.0f} s")
    as_of, started = _now(), time.perf_counter()
    with as_role(LEDGER) as conn:
        outcomes = {conn.execute(BUILD, (sid, as_of)).fetchone()[0] for sid in batch_of}
    assert outcomes == {"instructed"}
    figures.note("500 calculations", f"{time.perf_counter() - started:.0f} s")
    for name, sid in (("without", batch_of[1]), ("with", batch_of[-1]), ("with 2,000 donations, without", batch_of[0])):
        figures.part(f"one creator {name} a fixed amount",
                     "SELECT count(*) FROM public.ledger_payout_shares(%s, now(), NULL, NULL)", (sid,))
    figures.part("the payment blocks of one creator", "SELECT count(*) FROM public.payout_blocks_in_force(%s, now())",
                 (batch_of[1],))
    a, h, auth, uid = _admin_session(api, "volume")
    policy(uid)
    _monitor_ran()

    with as_role(LEDGER) as conn:
        conn.execute(f"SET statement_timeout = '{CLOSE_LIMIT}'")
        closed = figures.step("close", lambda: _closed(conn, as_of), "closed")
    if closed:
        with fixture_db() as conn:
            batch, lines, left_out = conn.execute("SELECT id, line_count, excluded_count FROM public.ledger_payout_batches "
                                                  "WHERE as_of = %s", (as_of,)).fetchone()
        assert (lines, left_out) == (CREATORS, 0)
        figures.part("the check alone", "SELECT public.ledger_payout_batch_problem(%s, 'approve')", (batch,))
        digest = {"digest": _digest(batch)}
        for name, action, params, body in (("approve", "payout.batch.approve", digest, digest),
                                           ("manifest", "payout.manifest.export", {}, None),
                                           ("export", "payout.batch.export", {}, None)):
            grant = ceremony(a, h, auth, action, f"payout-batch:{batch}", params)["grant_id"]
            if not figures.step(name, lambda: a.post(f"{B}/{batch}/{name}", json=body,  # noqa: B023 (called at once)
                                                     headers={**h, GRANT: grant}).status_code, 200):  # noqa: B023
                break
    assert not figures.over, "; ".join(figures.lines)


def _closed(conn, as_of) -> str:
    return conn.execute("SELECT o_result FROM public.ledger_payout_batch_close(%s)", (as_of,)).fetchone()[0]
