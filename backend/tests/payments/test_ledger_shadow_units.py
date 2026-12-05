"""The Supabase (V1) shadow comparison (app.ledger.shadow) on synthetic V1 exports: pure, no database, no Supabase."""

import copy
import csv
import json
from decimal import Decimal

import pytest

from app.ledger import shadow
from app.ledger.check import creator_share

OWNER = {"format": shadow.INPUTS_FORMAT,
         "l_acct_1": {"accounts": [{"label": "A", "key_id": "rzp_live_TESTaaaaaa", "live": True,
                                    "v2_account": "primary"},
                                   {"label": "B", "key_id": "rzp_live_TESTbbbbbb", "live": False}]},
         "l_fee_2": {"creators": []}}
ACCOUNTS = shadow.parse_owner_inputs(OWNER)
PERIOD = "2026-11-01..2026-11-30"
ZERO = dict.fromkeys(shadow.CLASSES, 0)


def _owner(**fees):
    """The synthetic owner inputs with L-FEE-2 decisions {slug: decision} (never real values)."""
    return shadow.parse_owner_inputs({**OWNER, "l_fee_2": {"creators": [{"slug": k, "decision": v}
                                                                        for k, v in fees.items()]}})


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
        account="primary", fee_bp=1100, rate=None, rate_id=None):
    creator = creator_share(gross, fee_bp, 0) if creator is None else creator
    return {"payment": payment, "donation": f"d-{payment}", "account": account, "currency": currency, "slug": slug,
            "streamers": 1, "gross": gross, "gross_inr": gross if gross_inr is None else gross_inr,
            "creator": creator, "creator_inr": creator if creator_inr is None else creator_inr,
            "rate": rate, "rate_id": rate_id, "fee_bp": fee_bp, "tds_bp": 0}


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
    assert report["ok"] and report["counts"] == {**ZERO, "exact_match": 1} and report["blocked"] == []


def test_an_inr_difference_is_a_mismatch_and_names_the_figures():
    report = shadow.compare(_export(_tx("t1", "pay_1"), _tx("t2", "pay_2")),
                            [_v2("pay_1"), _v2("pay_2", creator=8900)], ACCOUNTS)
    period = _only(report)
    assert period["class"] == "mismatch" and not report["ok"]
    assert [d.get("differs") for d in period["donations"]] == [None, ["creator", "creator_inr"]]


@pytest.mark.parametrize("v2, differs", [(_v2("pay_1", slug="beta"), ["creator_identity"]),
                                         (_v2("pay_1", account="secondary"), ["account"]),
                                         (_v2("pay_1", currency="USD"), ["currency"])],
                         ids=["creator", "account", "currency"])
def test_a_matched_donation_on_another_creator_account_or_currency_is_a_mismatch(v2, differs):
    report = shadow.compare(_export(_tx("t1", "pay_1")), [v2], ACCOUNTS)
    period = _only(report)
    assert (period["class"], period["donations"][0]["differs"]) == ("mismatch", differs)
    assert report["blocked"] == [{"creator": "alpha", "period": PERIOD, "payout": "p1", "class": "mismatch"}]


# ── L-FX-1 (owner 2026-12-05): explained only when fully reconciled, otherwise blocking ──

def _usd(**kw):
    """USD 10.00 at 11 %: V1 converts at its static 83.00 (830.00, net 8.90 -> 738.70)."""
    return _tx("t1", "pay_1", **{"amount": "10.00", "net": "8.90", "currency": "USD", "amount_inr": "830.00",
                                 "net_inr": "738.70", **kw})


def _usd_v2(**kw):
    """The same payment in V2 at the provisional ECB 83.5123: 835.12, and the OD-L1 rule on 83512 paise = 74326."""
    return _v2("pay_1", **{"gross": 1000, "currency": "USD", "gross_inr": 83512, "creator_inr": 74326,
                           "rate": Decimal("83.512300"), "rate_id": 7, **kw})


def test_a_foreign_difference_that_reconciles_on_both_rates_is_an_explained_difference_with_its_evidence():
    report = shadow.compare(_export(_usd()), [_usd_v2()], ACCOUNTS)
    period = _only(report)
    (row,) = period["donations"]
    assert (period["class"], row["class"]) == ("explained_difference", "explained_difference")
    assert row["fx"] == {"v1_rate": "83.00", "v2_rate": "83.512300", "v2_rate_id": 7,
                         "v2_basis": "provisional ECB snapshot; settlement FX is recorded separately (NEW-L1, G4)",
                         "delta_inr": {"gross_inr": 512, "creator_inr": 456}}
    assert row["v1"]["creator"] == row["v2"]["creator"] == 890  # the payment currency is compared exactly
    assert report["ok"] and report["blocked"] == [] and report["counts"] == {**ZERO, "explained_difference": 1}


def test_v1s_double_rounding_at_the_same_rate_is_explained_too():
    """USD 1.00 at 89.074 on both sides: V1 converts its rounded net (0.89 -> 79.28), V2 applies the rule to 8907 paise
    (7927), a one-paisa difference that both rates reproduce exactly."""
    v1 = _tx("t1", "pay_1", amount="1.00", net="0.89", currency="USD", amount_inr="89.07", net_inr="79.28")
    rates = [{"currency": "USD", "rate": "89.074"}]
    report = shadow.compare({**_export(v1), "currency_rates": rates},
                            [_v2("pay_1", gross=100, currency="USD", gross_inr=8907, creator_inr=7927,
                                 rate=Decimal("89.074"))],
                            ACCOUNTS)
    (row,) = _only(report)["donations"]
    assert row["class"] == "explained_difference" and row["fx"]["delta_inr"] == {"gross_inr": 0, "creator_inr": -1}


@pytest.mark.parametrize("v1, v2, differs", [
    (_usd(amount_inr="831.00"), _usd_v2(), ["gross_inr", "creator_inr"]),  # no V1 rate gives V1's INR
    (_usd(), _usd_v2(creator_inr=74327), ["gross_inr", "creator_inr"]),  # V2's INR does not follow from its rate
    (_usd(), _usd_v2(rate=None), ["gross_inr", "creator_inr"]),  # no V2 rate snapshot: nothing to reconcile with
    (_usd(), _usd_v2(gross_inr=83600, creator_inr=74404), ["gross_inr", "creator_inr"]),  # INR off V2's own rate
], ids=["v1-rate", "v2-rule", "v2-no-rate", "v2-rate"])
def test_an_unexplained_foreign_difference_is_a_mismatch_that_blocks_the_creators_payout(v1, v2, differs):
    report = shadow.compare(_export(v1), [v2], ACCOUNTS)
    period = _only(report)
    (row,) = period["donations"]
    assert (row["class"], row["differs"], row["reason"]) == (
        "mismatch", differs, "foreign difference not reconciled (L-FX-1)")
    assert "fx" not in row and not report["ok"]
    assert report["blocked"] == [{"creator": "alpha", "period": PERIOD, "payout": "p1", "class": "mismatch"}]


@pytest.mark.parametrize("v2, differs", [
    (_usd_v2(creator=891), ["creator", "gross_inr", "creator_inr"]),
    (_usd_v2(account="secondary"), ["account", "gross_inr", "creator_inr"]),
    (_usd_v2(slug="beta"), ["creator_identity", "gross_inr", "creator_inr"])], ids=["usd-figure", "account", "creator"])
def test_an_fx_explanation_never_covers_another_figure_creator_or_account(v2, differs):
    (row,) = _only(shadow.compare(_export(_usd()), [v2], ACCOUNTS))["donations"]
    assert (row["class"], row["differs"]) == ("mismatch", differs)


def test_one_unexplained_donation_blocks_its_period_even_beside_explained_ones():
    v1 = _export(_usd(), _tx("t2", "pay_2"))
    report = shadow.compare(v1, [_usd_v2(), _v2("pay_2", creator=8900)], ACCOUNTS)
    assert _only(report)["class"] == "mismatch" and not report["ok"]


# ── L-FEE-2 and L-ACCT-1: the owner's inputs, refused while missing ─────────────────

@pytest.mark.parametrize("fee", ["0", "10", "0.00", "10.0"])
def test_a_custom_rate_creator_without_an_l_fee_2_decision_refuses_the_run(fee):
    v1 = _export(_tx("t1", "pay_1", fee=fee), creators=(("c1", "alpha", fee),))
    with pytest.raises(shadow.InputError, match="custom-rate creator.s. with no L-FEE-2 decision: alpha"):
        shadow.compare(v1, [_v2("pay_1")], ACCOUNTS)


def test_a_custom_rate_on_a_transaction_alone_needs_a_decision_too():
    with pytest.raises(shadow.InputError, match="no L-FEE-2 decision: alpha"):
        shadow.compare(_export(_tx("t1", "pay_1", fee="0", net="99.99")), [_v2("pay_1", fee_bp=0)], ACCOUNTS)


@pytest.mark.parametrize("decision", ["keep", "11"])
def test_keep_or_11_is_compared_and_never_excuses_a_difference(decision):
    creators = (("c1", "alpha", "0"),)
    exact = shadow.compare(_export(_tx("t1", "pay_1", net="99.99", fee="0"), creators=creators),
                           [_v2("pay_1", fee_bp=0)], _owner(alpha=decision))
    assert (_only(exact)["class"], _only(exact)["flags"]) == ("exact_match", [f"L-FEE-2: {decision}"])
    wrong = shadow.compare(_export(_tx("t1", "pay_1", net="99.99", fee="0"), creators=creators),
                           [_v2("pay_1", fee_bp=1100)], _owner(alpha=decision))
    assert _only(wrong)["class"] == "mismatch" and not wrong["ok"]


def test_an_excluded_creator_is_reported_excluded_and_never_counts_as_a_comparison():
    creators = (("c1", "alpha", "11"), ("c2", "test", "0"))
    v1 = _export(_tx("t1", "pay_1"), _tx("t2", "pay_2", creator="c2", fee="0"), creators=creators,
                 payouts=(("p1", "c1"),))
    report = shadow.compare(v1, [_v2("pay_1"), _v2("pay_2", slug="test", creator=1)], _owner(test="exclude"))
    assert {p["creator"]: p["class"] for p in report["periods"]} == {"alpha": "exact_match", "test": "excluded"}
    assert report["ok"] and report["blocked"] == []
    only_excluded = shadow.compare(_export(_tx("t2-unpaid", "pay_2", creator="c2", fee="0"), creators=creators[1:],
                                           payouts=()), [_v2("pay_2", slug="test")], _owner(test="exclude"))
    assert not only_excluded["ok"]  # nothing compared proves nothing


@pytest.mark.parametrize("slug", ["ghost", "alpha"], ids=["unknown", "at-11-percent"])
def test_an_l_fee_2_entry_for_a_creator_not_at_a_custom_rate_refuses(slug):
    """A typo (or an 11 % creator) in L-FEE-2 must never exclude a creator from the comparison."""
    with pytest.raises(shadow.InputError, match=f"not at a 0 % or 10 % fee in the export: {slug}"):
        shadow.compare(_export(_tx("t1", "pay_1")), [_v2("pay_1")], _owner(**{slug: "exclude"}))


def test_a_v1_account_not_live_in_the_owners_list_refuses_the_run():
    """B is listed but not live, C is not listed at all: both refuse (L-ACCT-1)."""
    with pytest.raises(shadow.InputError, match=r"not live in the owner's list: B, C \(L-ACCT-1\)"):
        shadow.compare(_export(_tx("t1", "pay_1"), _tx("t2", "pay_2", account="B"), _tx("t3", "pay_3", account="C")),
                       [_v2("pay_1")], ACCOUNTS)


def _without(obj, *path):
    obj = copy.deepcopy(obj)
    target = obj
    for key in path[:-1]:
        target = target[key]
    del target[path[-1]]
    return obj


def _with(obj, value, *path):
    obj = copy.deepcopy(obj)
    target = obj
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return obj


@pytest.mark.parametrize("obj, message", [
    (None, "the file must be an object"),
    (_without(OWNER, "l_acct_1"), "the file lacks l_acct_1"),
    (_without(OWNER, "l_fee_2"), "the file lacks l_fee_2"),
    (_with(OWNER, "v0", "format"), "format must be"),
    (_with(OWNER, 1, "extra"), "unknown key.s. extra"),
    (_with(OWNER, [], "l_acct_1", "accounts"), "l_acct_1.accounts is empty"),
    (_with(OWNER, False, "l_acct_1", "accounts", 0, "live"), "lists no live account"),
    (_with(OWNER, "rzp_live_TESTaaaaaa:secretvalue", "l_acct_1", "accounts", 0, "key_id"), "never a secret"),
    (_with(OWNER, "", "l_acct_1", "accounts", 0, "key_id"), "never a secret"),
    (_with(OWNER, "yes", "l_acct_1", "accounts", 0, "live"), "live must be true or false"),
    (_without(OWNER, "l_acct_1", "accounts", 0, "v2_account"), "v2_account .a live account."),
    (_with(OWNER, "A", "l_acct_1", "accounts", 1, "label"), "account 'A' is listed twice"),
    (_with(OWNER, [{"slug": "x", "decision": "0"}], "l_fee_2", "creators"), "decision must be one of"),
    (_with(OWNER, [{"slug": "x", "decision": "keep"}] * 2, "l_fee_2", "creators"), "listed twice in l_fee_2"),
    (_with(OWNER, None, "l_fee_2", "creators"), "l_fee_2.creators must be a list"),
])
def test_missing_or_malformed_owner_inputs_refuse(obj, message):
    with pytest.raises(shadow.InputError, match=message):
        shadow.parse_owner_inputs(obj)


def test_the_parsed_owner_inputs_keep_only_live_accounts():
    assert ACCOUNTS == {"accounts": {"A": "primary"}, "fees": {}}
    assert _owner(alpha="keep")["fees"] == {"alpha": "keep"}


def test_the_cli_refuses_without_owner_inputs_before_it_reads_anything(tmp_path, capsys):
    assert shadow.main(["--export", str(tmp_path)]) == 2
    assert "no owner inputs given" in capsys.readouterr().err
    assert shadow.main(["--export", str(tmp_path), "--owner-inputs", str(tmp_path / "absent.json")]) == 2
    assert "does not exist" in capsys.readouterr().err
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    assert shadow.main(["--export", str(tmp_path), "--owner-inputs", str(tmp_path / "bad.json")]) == 2
    assert "unreadable" in capsys.readouterr().err
    (tmp_path / "ok.json").write_text(json.dumps(OWNER), encoding="utf-8")
    assert shadow.load_owner_inputs(tmp_path / "ok.json") == ACCOUNTS
    assert shadow.main(["--export", str(tmp_path), "--owner-inputs", str(tmp_path / "ok.json")]) == 2  # no export
    assert "missing export file" in capsys.readouterr().err


# ── OD-L4 (owner 2026-12-05): two consecutive clean periods ──────────────────────────

def _periods(*spans, bad=()):
    """One payout per (start, end) span for creator alpha, each with one INR donation; spans in `bad` mismatch."""
    v2 = [_v2(f"pay_{i}", creator=8900 if span in bad else None) for i, span in enumerate(spans)]
    return shadow.compare(_periods_export(*spans), v2, ACCOUNTS)


OCT, NOV, DEC = ("2026-10-01", "2026-10-31"), ("2026-11-01", "2026-11-30"), ("2026-12-01", "2026-12-31")


def test_two_adjacent_clean_periods_meet_od_l4_and_each_period_is_reported():
    report = _periods(NOV, OCT)
    assert report["od_l4"] == {"required": 2, "consecutive_clean": 2, "met": True, "periods": [
        {"period": "2026-10-01..2026-10-31", "clean": True, "creators": 1, "blocked": 0},
        {"period": "2026-11-01..2026-11-30", "clean": True, "creators": 1, "blocked": 0}]}


def test_one_clean_period_or_a_dirty_latest_period_does_not_meet_od_l4():
    assert _periods(NOV)["od_l4"]["consecutive_clean"] == 1 and not _periods(NOV)["od_l4"]["met"]
    dirty = _periods(OCT, NOV, DEC, bad=(DEC,))["od_l4"]
    assert (dirty["consecutive_clean"], dirty["met"]) == (0, False)
    assert [p["clean"] for p in dirty["periods"]] == [True, True, False]
    reset = _periods(OCT, NOV, DEC, bad=(NOV,))["od_l4"]
    assert (reset["consecutive_clean"], reset["met"]) == (1, False)


def test_a_gap_between_clean_periods_resets_the_run():
    """Provisional adjacency (G5 3.6 item 8): the next period starts the day after the previous one ends."""
    report = _periods(OCT, DEC)
    assert (report["ok"], report["od_l4"]["consecutive_clean"], report["od_l4"]["met"]) == (True, 1, False)


def test_an_unpaid_or_v2_only_problem_keeps_od_l4_unmet_even_with_clean_periods():
    report = _periods(OCT, NOV)
    assert report["od_l4"]["met"]
    v2_extra = shadow.compare(_periods_export(OCT, NOV), [*_periods_v2(2), _v2("pay_9")], ACCOUNTS)
    assert v2_extra["od_l4"]["consecutive_clean"] == 2 and not v2_extra["od_l4"]["met"] and not v2_extra["ok"]
    assert {"creator": "alpha", "period": "v2_only", "payout": None, "class": "unclassified"} in v2_extra["blocked"]


def _periods_export(*spans):
    v1 = {"creators": [{"id": "c1", "slug": "alpha", "platform_fee": "11"}], "transactions": [], "payouts": [],
          "payout_payments": [], "payout_deductions": [], "currency_rates": []}
    for i, (start, end) in enumerate(spans):
        v1["payouts"].append({"id": f"p{i}", "creator_id": "c1", "period_start": start, "period_end": end})
        v1["transactions"].append(_tx(f"t{i}", f"pay_{i}"))
        v1["payout_payments"].append({"payout_id": f"p{i}", "transaction_id": f"t{i}"})
    return v1


def _periods_v2(n):
    return [_v2(f"pay_{i}") for i in range(n)]


def test_an_excluded_creator_does_not_dirty_a_period_and_a_period_of_only_excluded_creators_is_not_clean():
    creators = [{"id": "c1", "slug": "alpha", "platform_fee": "11"}, {"id": "c2", "slug": "test", "platform_fee": "0"}]
    v1 = {**_periods_export(OCT, NOV), "creators": creators}
    v1["payouts"].append({"id": "px", "creator_id": "c2", "period_start": NOV[0], "period_end": NOV[1]})
    v1["transactions"].append(_tx("tx", "pay_x", creator="c2", fee="0"))
    v1["payout_payments"].append({"payout_id": "px", "transaction_id": "tx"})
    report = shadow.compare(v1, [*_periods_v2(2), _v2("pay_x", slug="test", creator=1)], _owner(test="exclude"))
    assert report["od_l4"]["met"] and report["od_l4"]["periods"][1] == {
        "period": "2026-11-01..2026-11-30", "clean": True, "creators": 2, "blocked": 0}
    v1["payouts"].append({"id": "py", "creator_id": "c2", "period_start": DEC[0], "period_end": DEC[1]})
    report = shadow.compare(v1, [*_periods_v2(2), _v2("pay_x", slug="test", creator=1)], _owner(test="exclude"))
    assert report["od_l4"]["periods"][2]["clean"] is False and not report["od_l4"]["met"]


@pytest.mark.parametrize("start, end, message", [
    ("2026-11", "2026-11-30", "not a YYYY-MM-DD date"), ("2026-11-30", "2026-11-01", "ends before it starts")])
def test_a_period_that_is_not_a_date_range_refuses(start, end, message):
    with pytest.raises(shadow.InputError, match=message):
        _periods((start, end))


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
    assert report["counts"] == {**ZERO, "unclassified": 2} and not report["ok"]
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
