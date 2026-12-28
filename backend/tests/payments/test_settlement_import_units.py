"""The settlement report parser (migration 0094): pure, fixture files only (never a real report). The column mapping is
PROVISIONAL, so these fixtures follow the documented fields and sample arithmetic; a real export or API response replaces
them when the mapping is frozen."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.pq import TransactionStatus
from psycopg_pool import PoolTimeout

from app.auth.service import AuthError
from app.ledger import settlement_import as si
from app.routers import ledger_settlements as route

RZP_HEADER = "entity_id,type,debit,credit,amount,currency,fee,tax,settlement_id,settlement_utr,payment_id,settled_at\n"
ST_HEADER = ("automatic_payout_id,balance_transaction_id,reporting_category,currency,gross,fee,net,payment_intent_id,"
             "created,customer_facing_amount,customer_facing_currency,exchange_rate\n")


def rzp(*lines: str, header: str = RZP_HEADER) -> bytes:
    return (header + "".join(line + "\n" for line in lines)).encode()


def st(*lines: str, header: str = ST_HEADER) -> bytes:
    return (header + "".join(line + "\n" for line in lines)).encode()


def refused(provider: str, data: bytes, unit: str = "minor") -> si.SettlementFileError:
    with pytest.raises(si.SettlementFileError) as caught:
        si.parse_report(provider, data, unit)
    return caught.value


def test_the_mapping_is_marked_provisional_and_the_formats_are_named():
    assert si.MAPPING == "provisional" and (si.RAZORPAY_FORMAT, si.STRIPE_FORMAT) == (
        "razorpay-recon-1", "stripe-itemised-1")
    assert si.sha256_hex(b"abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_a_razorpay_report_in_minor_units_follows_the_documented_sample_arithmetic():
    parsed = si.parse_report("razorpay", rzp(
        "pay_AAA111,payment,0,97100,100000,INR,2900,0,setl_X1,UTR1,,1796000000",  # credit 97100 = 100000 - 2900
        "rfnd_BBB222,refund,10000,0,10000,INR,0,0,setl_X1,UTR1,pay_AAA111,1796000100",
        "adj_CCC333,adjustment,500,0,500,INR,0,0,setl_X1,,,",
        "trf_DDD444,transfer,100296,0,100000,INR,296,46,setl_X1,,pay_AAA111,"), "minor")
    assert (parsed.format_version, parsed.amount_unit) == ("razorpay-recon-1", "minor")
    pay, refund, adjustment, transfer = parsed.rows
    assert (pay["kind"], pay["provider_payment_id"], pay["gross_minor"], pay["fee_minor"], pay["tax_minor"],
            pay["net_minor"]) == ("payment", "pay_AAA111", 100000, 2900, 0, 97100)
    assert (pay["settlement_ref"], pay["utr"], pay["occurred_at"], pay["settled_at"]) == (
        "setl_X1", "UTR1", "2026-11-30T00:53:20Z", "2026-11-30T00:53:20Z")
    assert pay["settled"] is True and pay["on_hold"] is None  # settled inferred from settled_at (provisional)
    assert (refund["kind"], refund["gross_minor"], refund["net_minor"], refund["provider_payment_id"]) == (
        "refund", -10000, -10000, "pay_AAA111") and refund["settled"] is True
    assert (adjustment["kind"], adjustment["net_minor"], adjustment["provider_payment_id"], adjustment["settled"]) == (
        "adjustment", -500, None, None)
    # a transfer's own sample figures do not add up: its net is the signed debit, its gross is derived, it is never compared
    assert (transfer["kind"], transfer["net_minor"], transfer["gross_minor"], transfer["provider_payment_id"]) == (
        "transfer", -100296, -99954, "pay_AAA111")
    assert all(r["provider_status"] is None and r["available_on"] is None for r in parsed.rows)


def test_a_razorpay_report_in_major_units_and_with_other_header_spellings_and_explicit_flags():
    data = rzp("pay_AAA111,payment,0,976.40,1000.00,INR,20.00,3.60,setl_X1,UTR1,,2026-12-01 10:00:00",
               header="Entity ID,Type,Debit,Credit,Amount,Currency,Fee,Tax,Settlement-ID,Settlement UTR,Payment ID,Settled At\n")
    row = si.parse_report("razorpay", "﻿".encode() + data, "major").rows[0]  # a BOM, spaces and dashes in headers
    assert (row["gross_minor"], row["fee_minor"], row["tax_minor"], row["net_minor"]) == (100000, 2000, 360, 97640)
    assert row["occurred_at"] == "2026-12-01T10:00:00Z" and row["settled"] is True
    flagged = rzp("pay_1,payment,0,100,100,INR,0,0,setl_1,,,,false,true",
                  header=RZP_HEADER.rstrip() + ",settled,on_hold\n")
    row = si.parse_report("razorpay", flagged, "minor").rows[0]
    assert (row["settled"], row["on_hold"], row["settled_at"]) == (False, True, None)  # explicit flags win; no time
    unknown = si.parse_report("razorpay", rzp("pay_1,payment,0,100,100,INR,0,0,setl_1,,,"), "minor").rows[0]
    assert unknown["settled"] is None  # nothing says it is settled: the database reads it as pending


def test_a_stripe_itemised_report_in_major_units():
    parsed = si.parse_report("stripe", st(
        "po_1,txn_1,charge,usd,100.00,3.20,96.80,pi_X1,2026-12-01 10:00:00,,,",
        "po_1,txn_2,refund,usd,-25.00,0.00,-25.00,pi_X1,2026-12-02T09:00:00+05:30,,,",
        "po_1,txn_3,dispute,usd,-100.00,15.00,-115.00,pi_X1,2026-12-03 00:00:00,,,",
        "po_1,txn_4,payout,usd,-45.30,0.00,-45.30,,2026-12-04 00:00:00,,,",
        "po_1,txn_5,charge,inr,8907.40,100.00,8807.40,pi_X2,2026-12-01 10:00:00,100.00,usd,89.074"), "major")
    charge, refund, dispute, payout, converted = parsed.rows
    assert (charge["kind"], charge["currency"], charge["gross_minor"], charge["fee_minor"], charge["net_minor"],
            charge["provider_payment_id"], charge["tax_minor"]) == ("payment", "USD", 10000, 320, 9680, "pi_X1", 0)
    assert (refund["kind"], refund["gross_minor"], refund["occurred_at"]) == ("refund", -2500, "2026-12-02T03:30:00Z")
    assert (dispute["kind"], payout["kind"], payout["provider_payment_id"]) == ("dispute", "payout", None)
    assert (converted["gross_minor"], converted["customer_facing_minor"], converted["customer_facing_currency"],
            converted["exchange_rate"]) == (890740, 10000, "USD", "89.074")
    assert all(r["provider_status"] == "available" and r["settled"] is None for r in parsed.rows)
    assert si.parse_report("stripe", st("po_1,txn_1,charge,usd,100,3,97,pi_X1,,,,"), "major").rows[0]["gross_minor"] == 10000
    dated = si.parse_report("stripe", st("po_1,txn_1,charge,usd,1.00,0,1.00,pi_1,,,,,2026-12-05",
                                         header=ST_HEADER.rstrip() + ",available_on\n"), "major")
    assert dated.rows[0]["available_on"] == "2026-12-05T00:00:00Z"


@pytest.mark.parametrize("provider, data, code", [
    ("razorpay", b"", "empty"),
    ("razorpay", RZP_HEADER.encode(), "empty"),  # a header and no line
    ("razorpay", b"\xff\xfe\xfd", "bad_encoding"),
    ("razorpay", b"entity_id,type\x00\n", "bad_encoding"),
    ("razorpay", b"entity_id,type,debit,credit,amount,currency,settlement_id\n", "empty"),
    ("razorpay", b"entity_id,type,debit,credit,currency,settlement_id\npay_1,payment,0,100,INR,setl_1\n", "missing_column"),
    ("razorpay", b"entity_id,type\npay_1,payment\n", "missing_column"),
    ("razorpay", b"entity_id,entity_id\n1,2\n", "duplicate_column"),
    ("razorpay", rzp("pay_1,voucher,0,100,100,INR,0,0,setl_1,,,"), "unknown_type"),
    ("razorpay", rzp("pay_1,payment,0,100,100,INR,0,0,,,,"), "bad_row"),  # a line with no settlement is not settled evidence
    ("razorpay", rzp("pay_1,payment,5,100,100,INR,0,0,setl_1,,,"), "bad_row"),  # both a credit and a debit
    ("razorpay", rzp("pay_1,payment,0,0,100,INR,0,0,setl_1,,,"), "bad_row"),  # neither
    ("razorpay", rzp("pay_1,payment,0,99,100,INR,0,0,setl_1,,,"), "bad_row"),  # credit is not amount - fee - tax
    ("razorpay", rzp("pay_1,payment,100,0,100,INR,0,0,setl_1,,,"), "bad_row"),  # a payment on the debit side
    ("razorpay", rzp("rfnd_1,refund,100,0,100,INR,0,0,setl_1,,,"), "bad_row"),  # a refund that names no payment
    ("razorpay", rzp("rfnd_1,refund,90,0,100,INR,0,0,setl_1,,pay_1,"), "bad_row"),  # debit is not amount + fee + tax
    ("razorpay", rzp("rfnd_1,refund,0,100,100,INR,0,0,setl_1,,pay_1,"), "bad_row"),  # a refund on the credit side
    ("razorpay", rzp("pay_1,payment,0,10.5,10.5,INR,0,0,setl_1,,,"), "bad_row"),  # a decimal in minor units
    ("razorpay", rzp("pay_1,payment,0,100,100,inr1,0,0,setl_1,,,"), "bad_row"),
    ("razorpay", rzp("pay 1,payment,0,100,100,INR,0,0,setl_1,,,"), "bad_row"),
    ("razorpay", rzp("pay_1,payment,0,100,100,INR,0,0,setl_1,UTR 1,,"), "bad_row"),
    ("razorpay", rzp("pay_1,payment,0,100,100,INR,0,0,setl_1,,,notadate"), "bad_row"),
    ("razorpay", rzp("pay_1,payment,0,100"), "bad_row"),  # a short row
    ("razorpay", rzp("pay_1,payment,0,100,100,INR,0,0,setl_1,,," + "x" * 2000), "bad_row"),  # a huge cell
    ("stripe", st("po_1,txn_1,mystery,usd,1.00,0,1.00,pi_1,,,,"), "unknown_type"),
    ("stripe", st(",txn_1,charge,usd,1.00,0,1.00,pi_1,,,,"), "bad_row"),  # no payout id: a pending balance
    ("stripe", st("po_1,txn_1,charge,usd,1.00,0.10,0.95,pi_1,,,,"), "bad_row"),  # net is not gross - fee
    ("stripe", st("po_1,txn_1,charge,usd,1.005,0,1.005,pi_1,,,,"), "bad_row"),  # three decimals
    ("stripe", st("po_1,txn_1,charge,jpy,100,0,100,pi_1,,,,"), "bad_row"),  # not a two-decimal currency
    ("stripe", st("po_1,txn_1,charge,usd,1.00,0,1.00,pi_1,,5.00,,"), "bad_row"),  # an amount with no currency
    ("stripe", st("po_1,txn_1,charge,usd,1.00,0,1.00,pi_1,,,,rate"), "bad_row"),
])
def test_a_bad_file_is_refused_whole(provider, data, code):
    unit = "major" if provider == "stripe" else "minor"
    assert refused(provider, data, unit).code == code


def test_the_amount_unit_and_provider_are_required_choices():
    assert refused("razorpay", rzp("pay_1,payment,0,100,100,INR,0,0,setl_1,,,"), "units").code == "bad_request"
    assert refused("paypal", b"x").code == "bad_request"


def test_limits_on_size_and_rows():
    assert refused("razorpay", b"a" * (si.MAX_BYTES + 1)).code == "too_large"
    many = [f"pay_{n},payment,0,100,100,INR,0,0,setl_1,,," for n in range(10_001)]
    assert refused("razorpay", rzp(*many)).code == "too_many_rows"
    assert len(si.parse_report("razorpay", rzp(*many[1:], ",,,,,,,,,,,"), "minor").rows) == 10_000  # and a blank line
    items = [f"po_1,txn_{n},charge,usd,1.00,0,1.00,pi_1,,,," for n in range(10_001)]
    assert refused("stripe", st(*items), "major").code == "too_many_rows"
    assert len(si.parse_razorpay(rzp(*many), "minor").rows) == 10_001  # the settlement sync's reading keeps its own limit
    assert len(si.parse_report("razorpay", rzp(*[f"pay_{n},payment,0,100,100,INR,0,0,setl_1,,," for n in range(50)]),
                               "minor").rows) == 50


@pytest.mark.parametrize("provider, line", [
    ("razorpay", "pay_1,payment,0,SECRETCELL,100,INR,0,0,setl_1,,,"),
    ("razorpay", "SECRETCELL!,payment,0,100,100,INR,0,0,setl_1,,,"),
    ("razorpay", "pay_1,SECRETCELL,0,100,100,INR,0,0,setl_1,,,"),
    ("stripe", "po_1,txn_1,charge,usd,SECRETCELL,0,1.00,pi_1,,,,"),
    ("stripe", "po_1,txn_1,charge,usd,1.00,0,1.00,SECRETCELL!,,,,"),
])
def test_an_error_names_a_row_and_a_column_but_never_a_cell_value(provider, line):
    data = rzp(line) if provider == "razorpay" else st(line)
    error = refused(provider, data, "major" if provider == "stripe" else "minor")
    assert "SECRETCELL" not in str(error) and "SECRETCELL" not in error.detail
    assert error.detail.startswith("row 2")  # the header is line 1, the bad line 2: a row number, then a column name


def test_blank_lines_are_skipped_and_a_blank_fee_is_zero():
    data = (RZP_HEADER + "\n" + "pay_1,payment,0,100,100,INR,,,setl_1,,,\n\n").encode()
    row = si.parse_report("razorpay", data, "minor").rows[0]
    assert (row["fee_minor"], row["tax_minor"], row["net_minor"], row["gross_minor"]) == (0, 0, 100, 100)


# ── what a failed import says: "nothing was stored" only when that is certain ────

class FakeDb:
    """One connection that fails where the test says; `status` is what it answers about its transaction afterwards."""

    def __init__(self, at: str, error: Exception, status: TransactionStatus = TransactionStatus.UNKNOWN):
        self.at, self.error, self.sent = at, error, []
        self.info = SimpleNamespace(transaction_status=status)

    def _reach(self, step: str) -> None:
        self.sent.append(step)
        if step == self.at:
            raise self.error

    @asynccontextmanager
    async def connection(self):
        self._reach("connect")
        yield self

    @asynccontextmanager
    async def transaction(self):
        self._reach("begin")
        yield
        self._reach("commit")

    @asynccontextmanager
    async def cursor(self, row_factory=None):
        yield self

    async def execute(self, sql, _args):
        self._reach("consume" if "stepup_consume" in sql else "preview" if "_preview(" in sql else "import")

    async def fetchone(self):
        return {"r": "ok"} if self.sent[-1] == "consume" else {"r": {"result": "imported", "batch_id": 1}}


def _asked(database: FakeDb, *, dry_run: bool = False, rows: int = 1) -> AuthError:
    body = rzp(*[f"pay_{n},payment,0,100,100,INR,0,0,setl_1,,," for n in range(rows)])

    async def stream():
        yield body
    request = SimpleNamespace(headers={}, stream=stream, app=SimpleNamespace(state=SimpleNamespace(db=database)))
    grant = SimpleNamespace(**dict.fromkeys(("grant_id", "user_id", "session_id", "action", "target", "params_hash"), "x"))
    with pytest.raises(AuthError) as caught:
        asyncio.run(route.import_settlement(
            request, provider="razorpay", amount_unit="minor", filename="TEST-ONLY.csv", expected_sha256=None,
            dry_run=dry_run, current=SimpleNamespace(user=SimpleNamespace(id=uuid.uuid4())),
            stepup=SimpleNamespace(bind=lambda target, params: grant)))
    return caught.value


FAILED, LOST = TransactionStatus.INERROR, TransactionStatus.UNKNOWN
CANCELLED, OTHER, GONE = psycopg.errors.QueryCanceled("x"), psycopg.errors.DiskFull("x"), psycopg.OperationalError("x")


@pytest.mark.parametrize("at, error, status, expected", [
    ("connect", PoolTimeout("x"), LOST, route._BUSY),
    ("consume", CANCELLED, FAILED, route._STOPPED),
    ("import", CANCELLED, FAILED, route._STOPPED),
    ("import", OTHER, FAILED, route._FAILED),
    # the same errors without the database's own word for it, and everything about the COMMIT
    ("begin", GONE, LOST, route._UNKNOWN),
    ("consume", GONE, LOST, route._UNKNOWN),
    ("import", GONE, LOST, route._UNKNOWN),
    ("import", CANCELLED, LOST, route._UNKNOWN),
    ("import", OTHER, TransactionStatus.INTRANS, route._UNKNOWN),
    ("import", OTHER, TransactionStatus.ACTIVE, route._UNKNOWN),
    ("commit", GONE, LOST, route._UNKNOWN),
    ("commit", CANCELLED, FAILED, route._UNKNOWN),
    ("commit", OTHER, TransactionStatus.IDLE, route._UNKNOWN),
])
def test_a_failed_import_says_nothing_was_stored_only_with_the_databases_own_word(at, error, status, expected):
    database = FakeDb(at, error, status)
    answer = _asked(database)
    assert (answer.status, answer.code, answer.error) == (503, *expected)
    assert ("Nothing was stored" in answer.error) == (answer.code == "not_stored") == (expected != route._UNKNOWN)
    assert database.sent[-1] == at


@pytest.mark.parametrize("at", ["connect", "preview"])
def test_a_failed_check_never_stored_anything(at):
    answer = _asked(FakeDb(at, GONE), dry_run=True)
    assert (answer.status, answer.code, answer.error) == (503, *route._CHECK_FAILED)


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_file_over_the_limit_is_refused_before_the_import_reaches_the_database(dry_run):
    database = FakeDb("none", GONE)
    answer = _asked(database, dry_run=dry_run, rows=10_001)
    assert (answer.status, answer.code) == (422, "too_many_rows") and database.sent == []
    assert answer.error == "The file has more than 10,000 lines. Nothing was stored. Export a shorter period."
