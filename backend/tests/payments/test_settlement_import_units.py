"""The settlement report parser (migration 0094): pure, fixture files only (never a real report). The column mapping is
PROVISIONAL, so these fixtures follow the documented fields and sample arithmetic; a real export or API response replaces
them when the mapping is frozen."""

import difflib
import importlib.util
from pathlib import Path

import pytest

from app.ledger import settlement_import as si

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
    many = rzp(*[f"pay_{n},payment,0,100,100,INR,0,0,setl_1,,," for n in range(si.MAX_ROWS + 1)])
    assert refused("razorpay", many).code == "too_many_rows"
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


# ── 0155: whether the provider reported each fee and tax ───────────────────────────────────────────────────────────

def test_an_explicit_zero_is_reported_and_a_blank_cell_is_not():
    rows = si.parse_report("razorpay", rzp("pay_1,payment,0,100,100,INR,0,0,setl_1,,,",
                                           "pay_2,payment,0,100,100,INR,,,setl_1,,,",
                                           "pay_3,payment,0,97,100,INR,3, ,setl_1,,,"), "minor").rows
    assert [(r["fee_minor"], r["fee_reported"], r["tax_minor"], r["tax_reported"]) for r in rows] == [
        (0, True, 0, True), (0, False, 0, False), (3, True, 0, False)]  # a space is blank too


def test_a_razorpay_report_without_fee_and_tax_columns_reports_neither():
    header = "entity_id,type,debit,credit,amount,currency,settlement_id,settlement_utr,payment_id,settled_at\n"
    row = si.parse_report("razorpay", rzp("pay_1,payment,0,100,100,INR,setl_1,,,", header=header), "minor").rows[0]
    assert (row["fee_minor"], row["fee_reported"], row["tax_minor"], row["tax_reported"]) == (0, False, 0, False)


def test_stripe_tax_is_never_reported_and_its_fee_is_only_when_given():
    rows = si.parse_report("stripe", st("po_1,txn_1,charge,usd,100,3,97,pi_X1,2026-12-01 10:00:00,,,",
                                        "po_1,txn_2,charge,usd,100,0,100,pi_X1,2026-12-01 10:00:00,,,",
                                        "po_1,txn_3,charge,usd,100,,100,pi_X1,2026-12-01 10:00:00,,,"), "minor").rows
    assert [(r["fee_minor"], r["fee_reported"]) for r in rows] == [(3, True), (0, True), (0, False)]
    assert all(r["tax_minor"] == 0 and r["tax_reported"] is False for r in rows)


@pytest.mark.parametrize("fee", ["abc", "1.5", "-", "0x10", "1e3"])
def test_a_malformed_fee_refuses_the_file_and_is_never_read_as_blank(fee):
    assert refused("razorpay", rzp(f"pay_1,payment,0,100,100,INR,{fee},0,setl_1,,,")).code == "bad_row"
    assert refused("stripe", st(f"po_1,txn_1,charge,usd,100,{fee},100,pi_X1,2026-12-01 10:00:00,,,")).code == "bad_row"


def test_the_import_of_0155_is_0124s_with_the_two_flags_and_the_isolation_check_only():
    """So the recorded owner's approval and the rule that a file changes no state the provider's API has read are still
    0124's, word for word; the downgrade restores that text."""
    def migration(name: str):
        path = Path(__file__).resolve().parents[3] / "database" / "migrations" / "versions" / name
        spec = importlib.util.spec_from_file_location(f"_{name[:4]}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    owner, evidence = migration("0124_settlement_owner_records.py"), migration("0155_ledger_settlement_evidence_reads.py")
    assert evidence.OLD_IMPORT == owner.IMPORT_SQL
    changed = [line for line in difflib.ndiff(owner.IMPORT_SQL.splitlines(), evidence.IMPORT.splitlines())
               if line[0] in "+-"]
    removed, added = ([line[2:].strip() for line in changed if line[0] == sign] for sign in "-+")
    assert removed == ["exchange_rate, occurred_at)", "(x.e ->> 'occurred_at')::timestamptz"]
    assert added == [*(line.strip() for line in evidence.READ_COMMITTED.splitlines()),
                     "exchange_rate, occurred_at, fee_reported, tax_reported)",
                     "(x.e ->> 'occurred_at')::timestamptz, (x.e ->> 'fee_reported')::boolean, "
                     "(x.e ->> 'tax_reported')::boolean"]
    for kept in ("public.ledger_settlement_owner_grant(", owner.FILE_IS_OLDER):
        assert evidence.IMPORT.count(kept) == 1
    assert "stepup_authorize(" not in evidence.IMPORT  # only the owner's check asks for the approval
