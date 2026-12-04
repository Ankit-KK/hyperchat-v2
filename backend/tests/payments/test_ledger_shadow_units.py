"""The Supabase (V1) shadow comparison (app.ledger.shadow) on synthetic V1 exports: pure, no database, no Supabase."""

import csv

import pytest

from app.ledger import shadow
from app.ledger.check import creator_share

ACCOUNTS = {"A": "primary"}
PERIOD = "2026-11-01..2026-11-30"


def _export(*transactions, creators=(("c1", "alpha", "11"),), deductions=(), payouts=(("p1", "c1"),)):
    """A V1 export: every transaction is linked to payout p1 unless its id ends in '-unpaid'."""
    return {"creators": [{"id": i, "slug": s, "platform_fee": f} for i, s, f in creators],
            "transactions": list(transactions),
            "payouts": [{"id": p, "creator_id": c, "period_start": "2026-11-01", "period_end": "2026-11-30"}
                        for p, c in payouts],
            "payout_payments": [{"payout_id": "p1", "transaction_id": t["id"]} for t in transactions
                                if not t["id"].endswith("-unpaid")],
            "payout_deductions": [{"payout_id": "p1", "amount": a} for a in deductions],
            "currency_rates": [{"currency": "USD", "rate": "83.00"}, {"currency": "USD", "rate": "84.50"}]}


def _tx(tid, payment, amount="99.99", net="88.99", creator="c1", currency="INR", amount_inr=None, net_inr=None,
        fee="11", status="pending", refunded="0.00", account="A"):
    return {"id": tid, "creator_id": creator, "razorpay_payment_id": payment, "razorpay_account": account,
            "currency": currency, "amount": amount, "net_amount": net, "amount_inr": amount_inr or amount,
            "net_amount_inr": net_inr or net, "platform_fee": fee, "status": status, "refunded_amount": refunded}


def _v2(payment, gross=9999, creator=None, slug="alpha", currency="INR", gross_inr=None, creator_inr=None,
        account="primary", fee_bp=1100):
    creator = creator_share(gross, fee_bp, 0) if creator is None else creator
    return {"payment": payment, "donation": f"d-{payment}", "account": account, "currency": currency, "slug": slug,
            "streamers": 1, "gross": gross, "gross_inr": gross if gross_inr is None else gross_inr,
            "creator": creator, "creator_inr": creator if creator_inr is None else creator_inr}


def _only(report, creator="alpha"):
    (period,) = [p for p in report["periods"] if p["creator"] == creator and p["period"] != "v2_only"]
    return period


# ── the five required cases ────────────────────────────────────────────────────────

def test_an_inr_donation_matches_exactly_under_the_v1_equivalent_rule():
    """G5 1: 99.99 at 11 % is 88.99 in V1 (creator rounded half away from zero); the ledger's OD-L1 rule agrees."""
    report = shadow.compare(_export(_tx("t1", "pay_1")), [_v2("pay_1")], ACCOUNTS)
    period = _only(report)
    assert (period["class"], period["period"], period["payout"], period["flags"]) == ("exact_match", PERIOD, "p1", [])
    assert period["donations"][0]["v1"] == period["donations"][0]["v2"] == {
        "gross": 9999, "gross_inr": 9999, "creator": 8899, "creator_inr": 8899}
    assert report["ok"] and report["counts"] == {"exact_match": 1, "mismatch": 0, "unclassified": 0}


def test_an_inr_difference_is_a_mismatch_and_names_the_figures():
    report = shadow.compare(_export(_tx("t1", "pay_1"), _tx("t2", "pay_2")),
                            [_v2("pay_1"), _v2("pay_2", creator=8900)], ACCOUNTS)
    period = _only(report)
    assert period["class"] == "mismatch" and not report["ok"]
    assert [d.get("differs") for d in period["donations"]] == [None, ["creator", "creator_inr"]]


@pytest.mark.parametrize("v2", [_v2("pay_1", slug="beta"), _v2("pay_1", account="secondary")],
                         ids=["creator", "account"])
def test_a_matched_donation_on_another_creator_or_account_is_a_mismatch(v2):
    period = _only(shadow.compare(_export(_tx("t1", "pay_1")), [v2], ACCOUNTS))
    assert period["class"] == "mismatch" and period["donations"][0]["differs"] in (["creator"], ["account"])


def test_a_foreign_difference_is_unclassified_awaiting_l_fx_1_never_a_mismatch_or_expected():
    usd = _tx("t1", "pay_1", amount="10.00", net="8.90", currency="USD", amount_inr="830.00", net_inr="738.70")
    report = shadow.compare(_export(usd), [_v2("pay_1", gross=1000, currency="USD", gross_inr=83512,
                                               creator_inr=74326)], ACCOUNTS)
    period = _only(report)
    (row,) = period["donations"]
    assert (period["class"], row["class"], row["reason"]) == (
        "unclassified", "unclassified", "foreign currency, awaiting L-FX-1")
    assert row["v1_rates"] == ["83.00", "84.50"] and "differs" not in row
    assert report["counts"]["mismatch"] == 0 and not report["ok"]


@pytest.mark.parametrize("fee", ["0", "10", "0.00", "10.0"])
def test_a_custom_rate_creator_is_flagged_on_top_of_its_class_and_never_excused(fee):
    bp = int(float(fee) * 100)
    creators = (("c1", "alpha", fee),)
    net = f"{creator_share(9999, bp, 0) / 100:.2f}"
    exact = shadow.compare(_export(_tx("t1", "pay_1", net=net, fee=fee), creators=creators),
                           [_v2("pay_1", fee_bp=bp)], ACCOUNTS)
    assert (_only(exact)["class"], _only(exact)["flags"]) == ("exact_match", ["custom rate, awaiting L-FEE-2"])
    wrong = shadow.compare(_export(_tx("t1", "pay_1", net=net, fee=fee), creators=creators),
                           [_v2("pay_1", fee_bp=1100)], ACCOUNTS)
    assert (_only(wrong)["class"], _only(wrong)["flags"]) == ("mismatch", ["custom rate, awaiting L-FEE-2"])


def test_a_custom_rate_on_a_transaction_flags_its_creator_too():
    report = shadow.compare(_export(_tx("t1", "pay_1", fee="0", net="99.99")), [_v2("pay_1", fee_bp=0)], ACCOUNTS)
    assert _only(report)["flags"] == ["custom rate, awaiting L-FEE-2"]


def test_a_v1_account_missing_from_the_live_list_refuses_the_run():
    with pytest.raises(shadow.InputError, match=r"not in the live list: B, C \(L-ACCT-1\)"):
        shadow.compare(_export(_tx("t1", "pay_1"), _tx("t2", "pay_2", account="B"), _tx("t3", "pay_3", account="C")),
                       [_v2("pay_1")], ACCOUNTS)
    with pytest.raises(shadow.InputError, match="no live account list"):
        shadow.parse_accounts([])
    with pytest.raises(shadow.InputError, match="LABEL=V2ACCOUNT"):
        shadow.parse_accounts(["A"])
    assert shadow.parse_accounts(["A=primary", " B = secondary "]) == {"A": "primary", "B": "secondary"}


def test_the_cli_refuses_without_an_account_list_before_it_reads_anything(tmp_path, capsys):
    assert shadow.main(["--export", str(tmp_path)]) == 2
    assert "no live account list" in capsys.readouterr().err


def test_a_payment_v1_names_twice_is_a_mismatch_on_every_copy_never_two_clean_matches():
    """Coordinator review of #259: a duplicated row (or a V1 double-record) must not pass as two exact matches."""
    report = shadow.compare(_export(_tx("t1", "pay_1"), _tx("t2", " pay_1 "), _tx("t3", "pay_3")),
                            [_v2("pay_1"), _v2("pay_3")], ACCOUNTS)
    period = _only(report)
    assert period["class"] == "mismatch" and not report["ok"]
    assert [(d["v1_transaction"], d["class"], d.get("differs")) for d in period["donations"]] == [
        ("t1", "mismatch", ["duplicate_in_v1"]), ("t2", "mismatch", ["duplicate_in_v1"]),
        ("t3", "exact_match", None)]
    assert [p["period"] for p in report["periods"]] == [PERIOD]  # pay_1 is named by V1, so it is not v2_only


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_v1_transaction_without_a_payment_id_is_unclassified_and_never_joined(blank):
    """Two blank ids are not a duplicate of each other, and a blank id never reaches the V2 join."""
    report = shadow.compare(_export(_tx("t1", blank), _tx("t2", blank), _tx("t3", "pay_3")), [_v2("pay_3")],
                            ACCOUNTS)
    period = _only(report)
    assert [(d["v1_transaction"], d["class"], d.get("reason")) for d in period["donations"]] == [
        ("t1", "unclassified", "no payment id in V1"), ("t2", "unclassified", "no payment id in V1"),
        ("t3", "exact_match", None)]
    assert period["class"] == "unclassified" and "donation" not in period["donations"][0]


# ── what an open decision or missing evidence governs is unclassified ──────────────

def test_nothing_matched_is_never_an_exact_match():
    report = shadow.compare(_export(_tx("t1", "pay_1")), [_v2("pay_9")], ACCOUNTS)
    assert _only(report)["donations"][0]["reason"] == "absent in the V2 ledger"
    (v2_only,) = [p for p in report["periods"] if p["period"] == "v2_only"]
    assert v2_only["donations"][0]["reason"] == "absent in the V1 export"
    assert report["counts"] == {"exact_match": 0, "mismatch": 0, "unclassified": 2} and not report["ok"]
    assert not shadow.compare(_export(payouts=()), [], ACCOUNTS)["ok"]  # an empty comparison proves nothing


def test_deductions_partial_refunds_and_empty_payouts_are_unclassified():
    deducted = _only(shadow.compare(_export(_tx("t1", "pay_1"), deductions=("50.00",)), [_v2("pay_1")], ACCOUNTS))
    assert (deducted["class"], deducted["notes"]) == ("unclassified", ["payout deductions, awaiting L-ADJ-1"])
    partial = _only(shadow.compare(_export(_tx("t1", "pay_1", refunded="20.00")), [_v2("pay_1")], ACCOUNTS))
    assert partial["donations"][0]["reason"] == "partial refund before payout (G5 3.6 item 3)"
    empty = _only(shadow.compare(_export(), [], ACCOUNTS))
    assert (empty["class"], empty["notes"]) == ("unclassified", ["payout with no linked transaction (G5 3.6 item 5)"])


def test_a_full_v1_refund_matches_a_ledger_reversed_to_zero():
    report = shadow.compare(_export(_tx("t1", "pay_1", status="refunded", refunded="99.99")),
                            [_v2("pay_1", gross=0, creator=0)], ACCOUNTS)
    assert _only(report)["class"] == "exact_match"


def test_an_unpaid_transaction_is_its_own_period():
    report = shadow.compare(_export(_tx("t1-unpaid", "pay_1")), [_v2("pay_1")], ACCOUNTS)
    periods = {p["period"]: p["class"] for p in report["periods"]}
    assert periods == {"unpaid": "exact_match", PERIOD: "unclassified"}


# ── input refusal ──────────────────────────────────────────────────────────────────

def _write(directory, v1):
    for name, columns in shadow.V1_FILES.items():
        with (directory / f"{name}.csv").open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
            w.writeheader()
            w.writerows(v1[name])


def test_the_export_round_trips_and_a_missing_column_or_file_refuses(tmp_path):
    v1 = _export(_tx("t1", "pay_1"))
    _write(tmp_path, v1)
    assert shadow.compare(shadow.read_export(tmp_path), [_v2("pay_1")], ACCOUNTS)["ok"]
    (tmp_path / "payout_deductions.csv").write_text("payout_id\n", encoding="utf-8")
    with pytest.raises(shadow.InputError, match="payout_deductions.csv lacks column"):
        shadow.read_export(tmp_path)
    (tmp_path / "payout_deductions.csv").unlink()
    with pytest.raises(shadow.InputError, match="missing export file payout_deductions.csv"):
        shadow.read_export(tmp_path)


@pytest.mark.parametrize("value", ["1.005", "abc", "NaN", "Infinity", ""])
def test_money_is_exact_two_decimals_or_refused(value):
    with pytest.raises(shadow.InputError):
        shadow.minor(value, "x")
    assert shadow.minor("1234.56", "x") == 123456 and shadow.minor("-0.01", "x") == -1


def test_an_unknown_creator_or_payout_refuses():
    with pytest.raises(shadow.InputError, match="not in creators.csv"):
        shadow.compare(_export(_tx("t1", "pay_1", creator="c9")), [], ACCOUNTS)
    with pytest.raises(shadow.InputError, match="payouts.csv lacks"):
        shadow.compare(_export(_tx("t1", "pay_1"), payouts=()), [], ACCOUNTS)


def test_the_v2_read_is_one_select_on_the_ledger_and_the_report_names_no_payout_amount():
    sql = shadow.V2_ROWS.lower()
    assert sql.lstrip().startswith("select") and not any(
        w in sql for w in ("insert", "update", "delete", "truncate", "call ", "for update", "for share"))
    report = shadow.compare(_export(_tx("t1", "pay_1")), [_v2("pay_1")], ACCOUNTS)
    assert "payable" not in repr(report) and "instruction" not in repr(report)
