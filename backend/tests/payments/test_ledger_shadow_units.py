"""The Supabase (V1) shadow comparison (app.ledger.shadow) on synthetic V1 exports: pure, no database, no Supabase."""

import contextlib
import copy
import csv
import datetime
import hashlib
import json
from decimal import Decimal

import pytest
from psycopg._queries import PostgresQuery
from psycopg.adapt import Transformer

from app.ledger import shadow
from app.ledger.check import creator_share
from tests.payments.test_ledger_units import row, stripe_row

OWNER = {"format": shadow.INPUTS_FORMAT,
         "l_acct_1": {"accounts": [{"label": "A", "key_id": "rzp_live_TESTaaaaaa", "live": True,
                                    "v2_account": "primary"},
                                   {"label": "B", "key_id": "rzp_live_TESTbbbbbb", "live": False}]},
         "l_fee_2": {"creators": []}}
ACCOUNTS = shadow.parse_owner_inputs(OWNER)
PERIOD = "2026-11-01..2026-11-30"
ZERO = dict.fromkeys(shadow.CLASSES, 0)
AS_OF = ("--as-of", "2026-12-01T00:00:00+05:30")


def _owner(**fees):
    """The synthetic owner inputs with L-FEE-2 decisions {slug: decision} (never real values)."""
    return shadow.parse_owner_inputs({**OWNER, "l_fee_2": {"creators": [{"slug": k, "decision": v}
                                                                        for k, v in fees.items()]}})


def _creator(slug, net, **over):
    """A V2 creator row whose ledger nets to `net`, all of it payable, under an open rule without holdback or reserve."""
    return {"slug": slug, "status": "active", "kyc_holds": [], "other_inr": 0, "adjustments": 0, "instructed": 0,
            "creator_inr": net, "eligible": net, "reserved": 0, "withheld": 0, "adjusted": 0, "waived": 0,
            "instructed_before": 0, "payable": net, "max_fee_bp": 1100, "ledger_at": net, "due_at_once": True,
            "other_payable": False, "gate": [], **over}


def _compare(v1, v2, inputs, postings=(), **creator):
    """shadow.compare with V2's creator rows derived from the donations; `creator` overrides them on every creator."""
    slugs = {c["slug"] for c in v1["creators"]} | {r["slug"] for r in v2}
    creators = [_creator(s, sum(r["creator_inr"] for r in v2 if r["slug"] == s), **creator) for s in sorted(slugs)]
    return shadow.compare(v1, v2, creators, inputs, list(postings))


def _export(*transactions, creators=(("c1", "alpha", "11"),), deductions=(), payouts=(("p1", "c1"),), status="paid",
            total=None, creator_status="active"):
    """A V1 export: every transaction is linked to payout p1 unless its id ends in '-unpaid'. A payout's net_amount is
    what V1 pays for its donations unless `total` says otherwise."""
    net = sum(Decimal(t["net_amount_inr"]) for t in transactions
              if not t["id"].endswith("-unpaid") and t["status"] != "refunded") - sum(map(Decimal, deductions))
    return {"creators": [{"id": i, "slug": s, "platform_fee": f, "status": creator_status} for i, s, f in creators],
            "transactions": list(transactions),
            "payouts": [{"id": p, "creator_id": c, "period_start": "2026-11-01", "period_end": "2026-11-30",
                         "status": status, "net_amount": total or str(net)}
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
        account="primary", fee_bp=1100, rate=None, rate_id=None, reversed=0, withheld=(), final=False):
    creator = creator_share(gross, fee_bp, 0) if creator is None else creator
    return {"payment": payment, "donation": f"d-{payment}", "account": account, "currency": currency, "slug": slug,
            "streamers": 1, "gross": gross, "gross_inr": gross if gross_inr is None else gross_inr,
            "creator": creator, "creator_inr": creator if creator_inr is None else creator_inr,
            "reversed": reversed, "withheld": list(withheld), "rate": rate, "rate_id": rate_id, "fee_bp": fee_bp,
            "final": final, "tds_bp": 0}


def _only(report, creator="alpha"):
    (period,) = [p for p in report["periods"] if p["creator"] == creator and p["period"] != "v2_only"]
    return period


# ── the five required cases ────────────────────────────────────────────────────────

def test_an_inr_donation_matches_exactly_under_the_v1_equivalent_rule():
    """G5 1: 99.99 at 11 % is 88.99 in V1 (creator rounded half away from zero); the ledger's OD-L1 rule agrees."""
    report = _compare(_export(_tx("t1", "pay_1")), [_v2("pay_1")], ACCOUNTS)
    period = _only(report)
    assert (period["class"], period["period"], period["payout"], period["flags"]) == ("exact_match", PERIOD, "p1", [])
    assert period["donations"][0]["v1"] == period["donations"][0]["v2"] == {
        "gross": 9999, "gross_inr": 9999, "creator": 8899, "creator_inr": 8899}
    assert report["ok"] and report["counts"] == {**ZERO, "exact_match": 1} and report["blocked"] == []


def test_an_inr_difference_is_a_mismatch_and_names_the_figures():
    report = _compare(_export(_tx("t1", "pay_1"), _tx("t2", "pay_2")),
                            [_v2("pay_1"), _v2("pay_2", creator=8900)], ACCOUNTS)
    period = _only(report)
    assert period["class"] == "mismatch" and not report["ok"]
    assert [d.get("differs") for d in period["donations"]] == [None, ["creator", "creator_inr"]]


@pytest.mark.parametrize("v2, differs", [(_v2("pay_1", slug="beta"), ["creator_identity"]),
                                         (_v2("pay_1", account="secondary"), ["account"]),
                                         (_v2("pay_1", currency="USD"), ["currency"])],
                         ids=["creator", "account", "currency"])
def test_a_matched_donation_on_another_creator_account_or_currency_is_a_mismatch(v2, differs):
    report = _compare(_export(_tx("t1", "pay_1")), [v2], ACCOUNTS)
    period = _only(report)
    assert (period["class"], period["donations"][0]["differs"]) == ("mismatch", differs)
    assert report["blocked"][0] == {"creator": "alpha", "period": PERIOD, "payout": "p1", "class": "mismatch"}
    assert [(b["creator"], b["period"]) for b in report["blocked"][1:]] == (
        [("beta", "creator"), ("alpha", "payable"), ("beta", "payable")] if differs == ["creator_identity"] else [])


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
    report = _compare(_export(_usd()), [_usd_v2()], ACCOUNTS)
    period = _only(report)
    (row,) = period["donations"]
    assert (period["class"], row["class"]) == ("explained_difference", "explained_difference")
    assert row["fx"] == {"v1_rate": "83.00", "v2_rate": "83.512300", "v2_rate_id": 7,
                         "v2_basis": "provisional ECB snapshot; settlement FX is recorded separately (NEW-L1, G4)",
                         "delta_inr": {"gross_inr": 512, "creator_inr": 456}}
    assert row["v1"]["creator"] == row["v2"]["creator"] == 890  # the payment currency is compared exactly
    assert report["ok"] and report["blocked"] == [] and report["counts"] == {**ZERO, "explained_difference": 1}


def test_a_final_exchange_rate_is_named_as_such_and_still_has_to_reproduce_the_figures():
    """0122: the INR figures follow the evidenced rate; 835.00 at 83.5 with the OD-L1 rule (743.15)."""
    final = {"gross_inr": 83500, "creator_inr": 74315, "rate": Decimal("83.50000000"), "rate_id": None, "final": True}
    (row,) = _only(_compare(_export(_usd()), [_usd_v2(**final)], ACCOUNTS))["donations"]
    assert row["class"] == "explained_difference"
    assert (row["fx"]["v2_rate"], row["fx"]["v2_basis"]) == ("83.50000000", "evidenced settlement rate (0122)")
    (row,) = _only(_compare(_export(_usd()), [_usd_v2(**{**final, "creator_inr": 74326})], ACCOUNTS))["donations"]
    assert row["class"] != "explained_difference"


def test_v1s_double_rounding_at_the_same_rate_is_explained_too():
    """USD 1.00 at 89.074 on both sides: V1 converts its rounded net (0.89 -> 79.28), V2 applies the rule to 8907 paise
    (7927), a one-paisa difference that both rates reproduce exactly."""
    v1 = _tx("t1", "pay_1", amount="1.00", net="0.89", currency="USD", amount_inr="89.07", net_inr="79.28")
    rates = [{"currency": "USD", "rate": "89.074"}]
    report = _compare({**_export(v1), "currency_rates": rates},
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
    report = _compare(_export(v1), [v2], ACCOUNTS)
    period = _only(report)
    (row,) = period["donations"]
    assert (row["class"], row["differs"], row["reason"]) == (
        "mismatch", differs, "foreign difference not reconciled (L-FX-1)")
    assert "fx" not in row and not report["ok"]
    assert report["blocked"] == [{"creator": "alpha", "period": PERIOD, "payout": "p1", "class": "mismatch"},
                                 {"creator": "alpha", "period": "payable", "payout": None, "class": "mismatch"}]


@pytest.mark.parametrize("v2, differs", [
    (_usd_v2(creator=891), ["creator", "gross_inr", "creator_inr"]),
    (_usd_v2(account="secondary"), ["account", "gross_inr", "creator_inr"]),
    (_usd_v2(slug="beta"), ["creator_identity", "gross_inr", "creator_inr"])], ids=["usd-figure", "account", "creator"])
def test_an_fx_explanation_never_covers_another_figure_creator_or_account(v2, differs):
    (row,) = _only(_compare(_export(_usd()), [v2], ACCOUNTS))["donations"]
    assert (row["class"], row["differs"]) == ("mismatch", differs)


def test_one_unexplained_donation_blocks_its_period_even_beside_explained_ones():
    v1 = _export(_usd(), _tx("t2", "pay_2"))
    report = _compare(v1, [_usd_v2(), _v2("pay_2", creator=8900)], ACCOUNTS)
    assert _only(report)["class"] == "mismatch" and not report["ok"]


# ── L-FEE-2 and L-ACCT-1: the owner's inputs, refused while missing ─────────────────

@pytest.mark.parametrize("fee", ["0", "10", "0.00", "10.0"])
def test_a_custom_rate_creator_without_an_l_fee_2_decision_refuses_the_run(fee):
    v1 = _export(_tx("t1", "pay_1", fee=fee), creators=(("c1", "alpha", fee),))
    with pytest.raises(shadow.InputError, match="custom-rate creator.s. with no L-FEE-2 decision: alpha"):
        _compare(v1, [_v2("pay_1")], ACCOUNTS)


def test_a_custom_rate_on_a_transaction_alone_needs_a_decision_too():
    with pytest.raises(shadow.InputError, match="no L-FEE-2 decision: alpha"):
        _compare(_export(_tx("t1", "pay_1", fee="0", net="99.99")), [_v2("pay_1", fee_bp=0)], ACCOUNTS)


@pytest.mark.parametrize("decision", ["keep", "11"])
def test_keep_or_11_is_compared_and_never_excuses_a_difference(decision):
    creators = (("c1", "alpha", "0"),)
    exact = _compare(_export(_tx("t1", "pay_1", net="99.99", fee="0"), creators=creators),
                           [_v2("pay_1", fee_bp=0)], _owner(alpha=decision))
    assert (_only(exact)["class"], _only(exact)["flags"]) == ("exact_match", [f"L-FEE-2: {decision}"])
    wrong = _compare(_export(_tx("t1", "pay_1", net="99.99", fee="0"), creators=creators),
                           [_v2("pay_1", fee_bp=1100)], _owner(alpha=decision))
    assert _only(wrong)["class"] == "mismatch" and not wrong["ok"]


def test_an_excluded_creator_is_reported_excluded_and_never_counts_as_a_comparison():
    creators = (("c1", "alpha", "11"), ("c2", "test", "0"))
    v1 = _export(_tx("t1", "pay_1"), _tx("t2-unpaid", "pay_2", creator="c2", fee="0"), creators=creators)
    report = _compare(v1, [_v2("pay_1"), _v2("pay_2", slug="test", creator=1)], _owner(test="exclude"))
    assert [c["creator"] for c in report["creators"]] == ["alpha"]
    assert {p["creator"]: p["class"] for p in report["periods"]} == {"alpha": "exact_match", "test": "excluded"}
    assert report["ok"] and report["blocked"] == []
    only_excluded = _compare(_export(_tx("t2-unpaid", "pay_2", creator="c2", fee="0"), creators=creators[1:],
                                           payouts=()), [_v2("pay_2", slug="test")], _owner(test="exclude"))
    assert not only_excluded["ok"]  # nothing compared proves nothing


@pytest.mark.parametrize("slug", ["ghost", "alpha"], ids=["unknown", "at-11-percent"])
def test_an_l_fee_2_entry_for_a_creator_not_at_a_custom_rate_refuses(slug):
    """A typo (or an 11 % creator) in L-FEE-2 must never exclude a creator from the comparison."""
    with pytest.raises(shadow.InputError, match=f"not at a 0 % or 10 % fee in the export: {slug}"):
        _compare(_export(_tx("t1", "pay_1")), [_v2("pay_1")], _owner(**{slug: "exclude"}))


def test_a_v1_account_not_live_in_the_owners_list_refuses_the_run():
    """B is listed but not live, C is not listed at all: both refuse (L-ACCT-1)."""
    with pytest.raises(shadow.InputError, match=r"not live in the owner's list: B, C \(L-ACCT-1\)"):
        _compare(_export(_tx("t1", "pay_1"), _tx("t2", "pay_2", account="B"), _tx("t3", "pay_3", account="C")),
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
    assert shadow.main([*AS_OF, "--export", str(tmp_path)]) == 2
    assert "no owner inputs given" in capsys.readouterr().err
    assert shadow.main([*AS_OF, "--export", str(tmp_path), "--owner-inputs", str(tmp_path / "absent.json")]) == 2
    assert "does not exist" in capsys.readouterr().err
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    assert shadow.main([*AS_OF, "--export", str(tmp_path), "--owner-inputs", str(tmp_path / "bad.json")]) == 2
    assert "unreadable" in capsys.readouterr().err
    (tmp_path / "ok.json").write_text(json.dumps(OWNER), encoding="utf-8")
    assert shadow.load_owner_inputs(tmp_path / "ok.json") == ACCOUNTS
    assert shadow.main([*AS_OF, "--export", str(tmp_path), "--owner-inputs", str(tmp_path / "ok.json")]) == 2  # no export
    assert "missing export file" in capsys.readouterr().err


# ── OD-L4 (owner 2026-12-05): two consecutive clean periods ──────────────────────────

def _periods(*spans, bad=()):
    """One payout per (start, end) span for creator alpha, each with one INR donation; spans in `bad` mismatch."""
    v2 = [_v2(f"pay_{i}", creator=8900 if span in bad else None) for i, span in enumerate(spans)]
    return _compare(_periods_export(*spans), v2, ACCOUNTS)


OCT, NOV, DEC = ("2026-10-01", "2026-10-31"), ("2026-11-01", "2026-11-30"), ("2026-12-01", "2026-12-31")


def test_two_adjacent_clean_periods_meet_od_l4_and_each_period_is_reported():
    report = _periods(NOV, OCT)
    assert report["od_l4"] == {"required": 2, "consecutive_clean": 2, "met": True, "periods": [
        {"period": "2026-10-01..2026-10-31", "clean": True, "paid": True, "creators": 1, "blocked": 0},
        {"period": "2026-11-01..2026-11-30", "clean": True, "paid": True, "creators": 1, "blocked": 0}]}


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
    v2_extra = _compare(_periods_export(OCT, NOV), [*_periods_v2(2), _v2("pay_9")], ACCOUNTS)
    assert v2_extra["od_l4"]["consecutive_clean"] == 2 and not v2_extra["od_l4"]["met"] and not v2_extra["ok"]
    assert {"creator": "alpha", "period": "v2_only", "payout": None, "class": "unclassified"} in v2_extra["blocked"]


def _periods_export(*spans):
    v1 = {"creators": [{"id": "c1", "slug": "alpha", "platform_fee": "11", "status": "active"}],
          "transactions": [], "payouts": [],
          "payout_payments": [], "payout_deductions": [], "currency_rates": []}
    for i, (start, end) in enumerate(spans):
        v1["payouts"].append({"id": f"p{i}", "creator_id": "c1", "period_start": start, "period_end": end,
                              "status": "paid", "net_amount": "88.99"})
        v1["transactions"].append(_tx(f"t{i}", f"pay_{i}"))
        v1["payout_payments"].append({"payout_id": f"p{i}", "transaction_id": f"t{i}"})
    return v1


def _periods_v2(n):
    return [_v2(f"pay_{i}") for i in range(n)]


def test_an_excluded_creator_does_not_dirty_a_period_and_a_period_of_only_excluded_creators_is_not_clean():
    creators = [{"id": "c1", "slug": "alpha", "platform_fee": "11", "status": "active"},
                {"id": "c2", "slug": "test", "platform_fee": "0", "status": "active"}]
    v1 = {**_periods_export(OCT, NOV), "creators": creators}
    v1["payouts"].append({"id": "px", "creator_id": "c2", "period_start": NOV[0], "period_end": NOV[1],
                          "status": "paid", "net_amount": "88.99"})
    v1["transactions"].append(_tx("tx", "pay_x", creator="c2", fee="0"))
    v1["payout_payments"].append({"payout_id": "px", "transaction_id": "tx"})
    report = _compare(v1, [*_periods_v2(2), _v2("pay_x", slug="test", creator=1)], _owner(test="exclude"))
    assert report["od_l4"]["met"] and report["od_l4"]["periods"][1] == {
        "period": "2026-11-01..2026-11-30", "clean": True, "paid": True, "creators": 2, "blocked": 0}
    v1["payouts"].append({"id": "py", "creator_id": "c2", "period_start": DEC[0], "period_end": DEC[1],
                          "status": "paid", "net_amount": "0.00"})
    report = _compare(v1, [*_periods_v2(2), _v2("pay_x", slug="test", creator=1)], _owner(test="exclude"))
    assert report["od_l4"]["periods"][2]["clean"] is False and not report["od_l4"]["met"]


@pytest.mark.parametrize("start, end, message", [
    ("2026-11", "2026-11-30", "not a YYYY-MM-DD date"), ("2026-11-30", "2026-11-01", "ends before it starts")])
def test_a_period_that_is_not_a_date_range_refuses(start, end, message):
    with pytest.raises(shadow.InputError, match=message):
        _periods((start, end))


def test_a_payment_v1_names_twice_is_a_mismatch_on_every_copy_never_two_clean_matches():
    """Coordinator review of #259: a duplicated row (or a V1 double-record) must not pass as two exact matches."""
    report = _compare(_export(_tx("t1", "pay_1"), _tx("t2", " pay_1 "), _tx("t3", "pay_3")),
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
    report = _compare(_export(_tx("t1", blank), _tx("t2", blank), _tx("t3", "pay_3")), [_v2("pay_3")],
                            ACCOUNTS)
    period = _only(report)
    assert [(d["v1_transaction"], d["class"], d.get("reason")) for d in period["donations"]] == [
        ("t1", "unclassified", "no payment id in V1"), ("t2", "unclassified", "no payment id in V1"),
        ("t3", "exact_match", None)]
    assert period["class"] == "unclassified" and "donation" not in period["donations"][0]


# ── what an open decision or missing evidence governs is unclassified ──────────────

def test_nothing_matched_is_never_an_exact_match():
    report = _compare(_export(_tx("t1", "pay_1")), [_v2("pay_9")], ACCOUNTS)
    assert _only(report)["donations"][0]["reason"] == "absent in the V2 ledger"
    (v2_only,) = [p for p in report["periods"] if p["period"] == "v2_only"]
    assert v2_only["donations"][0]["reason"] == "absent in the V1 export"
    assert report["counts"] == {**ZERO, "unclassified": 2} and not report["ok"]
    assert not _compare(_export(payouts=()), [], ACCOUNTS)["ok"]  # an empty comparison proves nothing


def test_deductions_partial_refunds_and_empty_payouts_are_unclassified():
    deducted = _only(_compare(_export(_tx("t1", "pay_1"), deductions=("50.00",)), [_v2("pay_1")], ACCOUNTS))
    assert (deducted["class"], deducted["notes"]) == ("unclassified", ["payout deductions, awaiting L-ADJ-1"])
    partial = _only(_compare(_export(_tx("t1", "pay_1", refunded="20.00")),
                             [_v2("pay_1", reversed=2000)], ACCOUNTS))
    assert partial["donations"][0]["reason"] == "partial refund before payout (G5 3.6 item 3)"
    empty = _only(_compare(_export(), [], ACCOUNTS))
    assert (empty["class"], empty["notes"]) == ("unclassified", ["payout with no linked transaction (G5 3.6 item 5)"])


def test_a_full_v1_refund_matches_a_ledger_reversed_to_zero():
    report = _compare(_export(_tx("t1", "pay_1", status="refunded", refunded="99.99")),
                            [_v2("pay_1", gross=0, creator=0, reversed=9999)], ACCOUNTS)
    assert _only(report)["class"] == "exact_match"


def test_an_unpaid_transaction_is_its_own_period():
    report = _compare(_export(_tx("t1-unpaid", "pay_1")), [_v2("pay_1")], ACCOUNTS)
    periods = {p["period"]: p["class"] for p in report["periods"]}
    assert periods == {"unpaid": "exact_match", PERIOD: "unclassified"}


# ── S7 (9.7): refunds and disputes, payouts, balances and restrictions; nothing unexplained is ever clean ──

def _blocked(report, class_, period=PERIOD, payout="p1", creator="alpha"):
    assert not report["ok"] and not report["od_l4"]["met"]
    assert {"creator": creator, "period": period, "payout": payout, "class": class_} in report["blocked"], report


def _creator_row(report, slug="alpha"):
    (row,) = [c for c in report["creators"] if c["creator"] == slug]
    return row


@pytest.mark.parametrize("v1, v2, reversed_", [
    (_tx("t1", "pay_1"), _v2("pay_1", reversed=9999), {"v1": 0, "v2": 9999}),  # a lost dispute V1 never saw
    (_tx("t1", "pay_1", refunded="20.00"), _v2("pay_1"), {"v1": 2000, "v2": 0}),
    (_tx("t1", "pay_1", refunded="20.00"), _v2("pay_1", reversed=1999), {"v1": 2000, "v2": 1999}),
    (_tx("t1", "pay_1", status="refunded"), _v2("pay_1", gross=0, creator=0), {"v1": 9999, "v2": 0})],
    ids=["v2-only", "v1-only", "one-paisa", "full-not-applied"])
def test_a_reversal_on_one_side_or_of_another_amount_is_a_mismatch_even_when_the_figures_agree(v1, v2, reversed_):
    report = _compare(_export(v1), [v2], ACCOUNTS)
    (row,) = _only(report)["donations"]
    assert (row["class"], row["differs"], row["reversed"]) == ("mismatch", ["reversed"], reversed_)
    _blocked(report, "mismatch")


def test_a_donation_v2_withholds_is_unclassified_and_the_reason_is_named():
    report = _compare(_export(_tx("t1", "pay_1")), [_v2("pay_1", withheld=["chargeback_open"])], ACCOUNTS)
    (row,) = _only(report)["donations"]
    assert (row["class"], row["withheld"]) == ("unclassified", ["chargeback_open"])
    _blocked(report, "unclassified")
    # never hidden behind the FX explanation
    foreign = _compare(_export(_usd()), [_usd_v2(withheld=["refund_pending"])], ACCOUNTS)
    _blocked(foreign, "unclassified")


@pytest.mark.parametrize("total", ["89.00", "88.98", "0.00"])
def test_a_payout_total_that_is_not_its_donations_is_a_mismatch(total):
    report = _compare(_export(_tx("t1", "pay_1"), total=total), [_v2("pay_1")], ACCOUNTS)
    period = _only(report)
    assert (period["differs"], period["donations"][0]["class"]) == (["payout_total"], "exact_match")
    _blocked(report, "mismatch")


def test_a_deduction_never_hides_a_wrong_total():
    v1 = _export(_tx("t1", "pay_1"), deductions=("50.00",), total="88.99")  # the 50.00 was never taken off
    _blocked(_compare(v1, [_v2("pay_1")], ACCOUNTS), "mismatch")


def test_a_donation_refunded_after_v1_paid_it_is_not_clean():
    """Both sides now show zero, but V1 paid 88.99 it never recovered."""
    v1 = _export(_tx("t1", "pay_1", status="refunded", refunded="99.99"), total="88.99")
    report = _compare(v1, [_v2("pay_1", gross=0, creator=0, reversed=9999)], ACCOUNTS)
    assert _only(report)["notes"] == ["V1 paid a donation refunded since and never recovered it (OD-L3)"]
    _blocked(report, "unclassified")


def test_a_donation_in_two_payouts_is_a_mismatch_in_both():
    v1 = _export(_tx("t1", "pay_1"), payouts=(("p1", "c1"), ("p2", "c1")))
    v1["payout_payments"].append({"payout_id": "p2", "transaction_id": "t1"})
    report = _compare(v1, [_v2("pay_1")], ACCOUNTS)
    for payout in ("p1", "p2"):
        _blocked(report, "mismatch", payout=payout)
    assert {d["differs"][0] for p in report["periods"] for d in p["donations"]} == {"paid_twice_in_v1"}


def test_a_donation_in_another_creators_payout_is_a_mismatch_for_both_creators():
    v1 = _export(_tx("t1", "pay_1"), _tx("t2", "pay_2", creator="c2"),
                 creators=(("c1", "alpha", "11"), ("c2", "beta", "11")))
    report = _compare(v1, [_v2("pay_1"), _v2("pay_2", slug="beta")], ACCOUNTS)
    _blocked(report, "mismatch")
    _blocked(report, "mismatch", creator="beta")


def test_a_payout_linked_to_a_transaction_the_export_lacks_is_unclassified():
    v1 = _export(_tx("t1", "pay_1"))
    v1["payout_payments"].append({"payout_id": "p1", "transaction_id": "gone"})
    _blocked(_compare(v1, [_v2("pay_1")], ACCOUNTS), "unclassified")


def test_a_draft_payout_is_compared_but_its_period_neither_counts_nor_breaks_the_run():
    v1 = _periods_export(OCT, NOV, DEC)
    v1["payouts"][2]["status"] = "draft"
    report = _compare(v1, _periods_v2(3), ACCOUNTS)
    assert (report["ok"], report["od_l4"]["consecutive_clean"], report["od_l4"]["met"]) == (True, 2, True)
    assert [p["paid"] for p in report["od_l4"]["periods"]] == [True, True, False]
    v1["payouts"][1]["status"] = "draft"  # one finished period is not two
    assert _compare(v1, _periods_v2(3), ACCOUNTS)["od_l4"]["consecutive_clean"] == 1
    v1["payouts"][2]["net_amount"] = "1.00"  # a wrong draft blocks like any other
    assert _compare(v1, _periods_v2(3), ACCOUNTS)["od_l4"]["consecutive_clean"] == 0


def test_an_unknown_payout_status_is_unclassified():
    _blocked(_compare(_export(_tx("t1", "pay_1"), status="processing"), [_v2("pay_1")], ACCOUNTS), "unclassified")


def test_a_balance_no_listed_donation_explains_is_a_mismatch():
    """The V2 total is read on its own, so money that no compared donation carries cannot stay unseen."""
    report = _compare(_export(_tx("t1", "pay_1")), [_v2("pay_1")], ACCOUNTS, creator_inr=8900)
    row = _creator_row(report)
    assert (row["class"], row["differs"]) == ("mismatch", ["balance"])
    assert row["balance_difference_inr_paise"] == {"total": 1, "explained": 0, "unattributed": 1,
                                                   "blocked_donations": 0}
    _blocked(report, "mismatch", period="creator", payout=None)


def test_a_balance_difference_is_split_into_its_parts_and_a_donations_mismatch_blocks_its_period_and_the_payable():
    v1 = _export(_usd(), _tx("t2", "pay_2"), _tx("t3-unpaid", "pay_3"))
    report = _compare(v1, [_usd_v2(), _v2("pay_2", creator=8902), _v2("pay_3")], ACCOUNTS)
    row = _creator_row(report)
    assert row["balance_difference_inr_paise"] == {"total": 459, "explained": 456, "unattributed": 0,
                                                   "blocked_donations": 3}
    assert row["class"] == "explained_difference"
    assert report["blocked"] == [{"creator": "alpha", "period": PERIOD, "payout": "p1", "class": "mismatch"},
                                 {"creator": "alpha", "period": "payable", "payout": None, "class": "mismatch"}]


@pytest.mark.parametrize("v2, reason", [({"adjustments": 1}, "L-ADJ-1"), ({"instructed": 1}, "V2 payout instruction")])
def test_v2_adjustments_and_instructions_are_unclassified(v2, reason):
    report = _compare(_export(_tx("t1", "pay_1")), [_v2("pay_1")], ACCOUNTS, **v2)
    assert reason in _creator_row(report)["reasons"][0]
    _blocked(report, "unclassified", period="creator", payout=None)


@pytest.mark.parametrize("v1_status, v2, class_", [
    ("active", {"kyc_holds": ["non_pan_kyc"]}, "mismatch"), ("active", {"status": "pending"}, "mismatch"),
    ("suspended", {}, "mismatch"), ("suspended", {"kyc_holds": ["non_pan_kyc"]}, "unclassified")],
    ids=["v2-kyc", "v2-status", "v1-only", "both"])
def test_a_payout_restriction_on_either_side_is_never_clean(v1_status, v2, class_):
    report = _compare(_export(_tx("t1", "pay_1"), creator_status=v1_status), [_v2("pay_1")], ACCOUNTS, **v2)
    assert _creator_row(report)["class"] == class_
    _blocked(report, class_, period="creator", payout=None)


def test_a_v1_creator_that_v2_does_not_know_is_unclassified():
    report = shadow.compare(_export(_tx("t1", "pay_1")), [_v2("pay_1")], [], ACCOUNTS, [])
    assert _creator_row(report)["reasons"] == ["not a V2 creator", "donations or payouts"]
    _blocked(report, "unclassified", period="creator", payout=None)


# ── gate P-9 items 1 to 4: every creator is compared, also one with no donation or payout ──

def _beside_a_clean_creator(v1_status="active", v2=(), postings=(), **inputs):
    """alpha is clean; beta has no V1 transaction, no V1 payout and no V2 donation. None: not in that system."""
    v1 = _export(_tx("t1", "pay_1"))
    if v1_status is not None:
        v1["creators"].append({"id": "c2", "slug": "beta", "platform_fee": "0" if inputs else "11", "status": v1_status})
    creators = [_creator("alpha", 8899)]
    if v2 is not None:
        creators.append(_creator("beta", 0, **dict(v2)))
    return shadow.compare(v1, [_v2("pay_1")], creators, _owner(**inputs) if inputs else ACCOUNTS,
                          list(postings))


@pytest.mark.parametrize("v1_status, v2, class_, why", [
    ("active", {"adjustments": 1}, "unclassified", "V2 ledger adjustments, awaiting L-ADJ-1"),
    ("suspended", {"adjustments": 1}, "mismatch", "restriction"),  # the case the review reproduced
    ("active", {"instructed": 1}, "unclassified", "an unvoided V2 payout instruction for a creator V1 still pays"),
    ("active", {"creator_inr": 5}, "mismatch", "balance"),
    ("active", {"status": "suspended"}, "mismatch", "restriction"),
    ("active", {"kyc_holds": ["non_pan_kyc"]}, "mismatch", "restriction"),
    ("suspended", {}, "mismatch", "restriction"),
    ("suspended", {"status": "suspended"}, "unclassified", "restricted on both sides; the reasons cannot be compared"),
    (None, {"adjustments": 1}, "unclassified", "V2 ledger adjustments, awaiting L-ADJ-1"),
    (None, {"instructed": 1}, "unclassified", "an unvoided V2 payout instruction"),
    (None, {"creator_inr": 5}, "unclassified", "a V2 ledger balance"),
    (None, {"status": "pending"}, "unclassified", "a payout restriction"),
    (None, {"kyc_holds": ["non_pan_kyc"]}, "unclassified", "a payout restriction"),
    ("suspended", None, "unclassified", "a payout restriction")])
def test_a_creator_without_donations_or_payouts_is_compared_and_blocks(v1_status, v2, class_, why):
    report = _beside_a_clean_creator(v1_status, v2)
    row = _creator_row(report, "beta")
    assert row["class"] == class_ and why in row.get("differs", []) + row["reasons"]
    _blocked(report, class_, period="creator", payout=None, creator="beta")
    assert [c["creator"] for c in report["one_system"]] == (["beta"] if None in (v1_status, v2) else [])


def test_a_creator_with_nothing_on_either_side_is_listed_and_does_not_block():
    report = _beside_a_clean_creator()
    assert _creator_row(report, "beta")["class"] == "exact_match" and report["ok"] and report["one_system"] == []


@pytest.mark.parametrize("v1_status, v2, missing", [("active", None, "V2"), (None, {}, "V1")])
def test_an_idle_creator_of_one_system_is_always_reported_and_does_not_block(v1_status, v2, missing):
    report = _beside_a_clean_creator(v1_status, v2)
    assert report["one_system"] == [{"creator": "beta", "class": "one_system_idle", "missing_in": missing}]
    assert _creator_row(report, "beta")["reasons"] == [f"not a {missing} creator"] and report["ok"]


def test_a_creator_the_owner_excluded_stays_excluded_without_activity():
    report = _beside_a_clean_creator("suspended", {"adjustments": 1}, beta="exclude")
    assert report["ok"] and [c["creator"] for c in report["creators"]] == ["alpha"]


def test_a_creator_slug_v1_lists_twice_refuses():
    """One of the two would hide the other's status."""
    v1 = _export(_tx("t1", "pay_1"), creators=(("c1", "alpha", "11"), ("c2", "alpha", "11")))
    with pytest.raises(shadow.InputError, match="more than once: alpha"):
        _compare(v1, [_v2("pay_1")], ACCOUNTS)


# ── incomplete V2 ledger data is never a zero balance ──

INCOMPLETE = [s for s, complete in shadow.POSTING_STATES.items() if not complete]


def _posting(state, creator="beta", donation="d-9", provider="razorpay"):
    return {"creator": creator, "provider": provider, "donation": donation, "state": state}


@pytest.mark.parametrize("over, state", [
    ({}, None), ({"pay15_hold": "H-CONFLICT"}, "held"),
    ({"pay15_applied": 5000, "pay15_event": 9}, "reversal_behind"),
    ({"pay15_applied": 5000, "pay15_hold": "H-CONFLICT"}, "held_behind"),
    ({"pay15_applied": 5000}, "invalid"), ({"c": 8901}, "invalid"), ({"imported": True}, "invalid"),
    ({"payment_status": "refunded"}, "invalid"), ({"k": 5000}, "invalid"),
    ({"d_gross": 1}, "invalid")])
@pytest.mark.parametrize("make", [row, stripe_row])
def test_the_posting_state_of_a_ledger_donation(make, over, state):
    want = [{"creator": "beta", "provider": make()["provider"], "donation": "d1", "state": state}] if state else []
    assert shadow.posting_states([], [make(**over)], {"s1": "beta"}) == want


def test_a_stripe_donation_with_a_wrong_fx_record_is_invalid():
    assert [p["state"] for p in shadow.posting_states([], [stripe_row(fx_inr=1)], {"s1": "beta"})] == ["invalid"]


def test_a_donation_without_entries_is_not_posted_or_outside_the_posters_scope():
    rows = [{"donation": "d1", "streamer_id": "s1", "provider": "stripe", "behind": True},
            {"donation": "d2", "streamer_id": "s1", "provider": "razorpay", "behind": False}]
    assert [(p["creator"], p["provider"], p["state"]) for p in shadow.posting_states(rows, [], {"s1": "beta"})] == [
        ("beta", "stripe", "not_posted"), ("beta", "razorpay", "outside_poster_scope")]


def test_every_state_but_a_hold_that_the_ledger_follows_is_incomplete():
    assert sorted(shadow.POSTING_STATES) == sorted([*INCOMPLETE, "held"]) and len(INCOMPLETE) == 5


@pytest.mark.parametrize("state", INCOMPLETE)
@pytest.mark.parametrize("v1_status, v2", [("active", {}), (None, {})], ids=["both", "v2_only"])
def test_an_incomplete_donation_blocks_and_is_named_with_its_creator(state, v1_status, v2):
    report = _beside_a_clean_creator(v1_status, v2, postings=[_posting(state), _posting(state, donation="d-8")])
    row = _creator_row(report, "beta")
    assert row["class"] == "unclassified" and f"incomplete V2 ledger data: 2 razorpay donation(s) {state}" in row["reasons"]
    assert not report["ok"] and {"creator": "beta", "period": "creator", "payout": None,
                                 "class": "unclassified"} in report["blocked"]
    assert report["v2_ledger"] == {
        "complete": False, "incomplete_creators": ["beta"], "zero_creators": [],
        "postings": [{"creator": "beta", "provider": "razorpay", "state": state, "complete": False, "count": 2,
                      "donations": ["d-8", "d-9"]}]}


def test_each_provider_has_its_own_row_and_reason():
    report = _beside_a_clean_creator(None, {}, postings=[_posting("not_posted"),
                                                         _posting("not_posted", donation="d-1", provider="stripe")])
    assert [(p["provider"], p["count"], p["donations"]) for p in report["v2_ledger"]["postings"]] == [
        ("razorpay", 1, ["d-9"]), ("stripe", 1, ["d-1"])]
    assert {f"incomplete V2 ledger data: 1 {p} donation(s) not_posted" for p in ("razorpay", "stripe")} <= set(
        _creator_row(report, "beta")["reasons"])


def test_a_genuine_zero_is_reported_apart_and_stays_clean():
    report = _beside_a_clean_creator(None, {})
    assert report["ok"] and _creator_row(report, "beta")["class"] == "one_system_idle"
    assert report["v2_ledger"] == {"complete": True, "incomplete_creators": [], "zero_creators": ["beta"],
                                   "postings": []}


@pytest.mark.parametrize("fact", [{"other_inr": 1}, {"adjustments": 1}])
def test_a_stripe_balance_or_an_adjustment_is_no_zero(fact):
    report = _beside_a_clean_creator(None, fact)
    assert report["v2_ledger"]["complete"] and report["v2_ledger"]["zero_creators"] == []
    assert report["ok"] is ("other_inr" in fact)  # V1 has nothing to compare a Stripe balance with


def test_a_hold_the_ledger_follows_is_listed_as_complete():
    report = _beside_a_clean_creator(None, {}, postings=[_posting("held")])
    assert report["ok"] and report["v2_ledger"]["complete"] and report["v2_ledger"]["postings"][0]["complete"]


def test_an_incomplete_donation_of_an_excluded_creator_still_blocks_the_run():
    report = _beside_a_clean_creator("active", {}, postings=[_posting("not_posted")], beta="exclude")
    assert not report["ok"] and report["v2_ledger"]["incomplete_creators"] == ["beta"]


@pytest.mark.parametrize("creator", ["alpha", "beta"], ids=["in_the_periods", "unknown_to_v1"])
def test_no_period_counts_toward_the_two_clean_ones_while_ledger_data_is_incomplete(creator):
    """beta is in no V1 period, so nothing in the periods themselves would show the gap."""
    v1 = _export(_tx("t1", "pay_1"), _tx("t2-unpaid", "pay_2"), payouts=(("p1", "c1"),))
    v1["payouts"].append({**v1["payouts"][0], "id": "p2", "period_start": "2026-12-01", "period_end": "2026-12-31"})
    v1["payout_payments"].append({"payout_id": "p2", "transaction_id": "t2-unpaid"})
    v1["payouts"] = [{**p, "net_amount": "88.99"} for p in v1["payouts"]]
    v2 = [_v2("pay_1"), _v2("pay_2")]
    assert _compare(v1, v2, ACCOUNTS)["od_l4"]["met"]
    od = _compare(v1, v2, ACCOUNTS, postings=[_posting("not_posted", creator)])["od_l4"]
    assert (od["met"], od["consecutive_clean"], [p["clean"] for p in od["periods"]]) == (False, 0, [False, False])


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
    assert _compare(shadow.read_export(tmp_path), [_v2("pay_1")], ACCOUNTS)["ok"]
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
        _compare(_export(_tx("t1", "pay_1", creator="c9")), [], ACCOUNTS)
    with pytest.raises(shadow.InputError, match="payouts.csv lacks"):
        _compare(_export(_tx("t1", "pay_1"), payouts=()), [], ACCOUNTS)


def test_the_v2_reads_are_selects():
    for sql in (shadow.V2_ROWS.lower(), shadow.V2_CREATORS.lower()):
        assert sql.lstrip().startswith("select") and not any(
            w in sql for w in ("insert", "update", "delete", "truncate", "call ", "for update", "for share"))


# ── gate P-9 item 5: the payable balance ──

def _payable(report, slug="alpha"):
    (row,) = [p for p in report["payable"] if p["creator"] == slug]
    return row


def _one(**creator):
    """One INR donation both systems agree on (creator share 8899); `creator` overrides V2's figures."""
    return _compare(_export(_tx("t1", "pay_1")), [_v2("pay_1")], ACCOUNTS, **creator)


def test_an_equal_payable_balance_is_an_exact_match():
    report = _one()
    assert report["ok"] and _payable(report) == {
        "creator": "alpha", "class": "exact_match", "differs": [], "reasons": [], "not_payable_now": [],
        "difference_inr_paise": {"total": 0, "explained": 0, "unexplained": 0}}


@pytest.mark.parametrize("over, reason", [
    ({"eligible": 8800, "withheld": 99, "payable": 8800}, "withheld"),
    ({"eligible": 8800, "payable": 8800, "due_at_once": False}, "not due"),
    ({"eligible": 8800, "payable": 8800, "due_at_once": None}, "not due"),  # no rule in force
    ({"reserved": 99, "payable": 8800}, "creator reserve"),
    ({"adjusted": -99, "payable": 8800}, "adjustments"),
    ({"waived": 99}, "fee waivers"),
    ({"instructed_before": 99, "payable": 8800}, "instructed before"),
    ({"adjusted": -9000, "payable": -101}, "carry-forward")])
def test_each_part_without_a_v1_counterpart_blocks_and_is_named_without_its_amount(over, reason):
    report = _one(**over)
    row = _payable(report)
    assert row["class"] == "unclassified" and f"{reason}: not zero" in row["reasons"] and row["differs"] == []
    _blocked(report, "unclassified", period="payable", payout=None)


def test_parts_that_cancel_out_still_show():
    """The payable equals V1's figure, but only because a reserve and an adjustment cancel."""
    report = _one(reserved=99, adjusted=99)
    assert _payable(report)["reasons"] == ["creator reserve: not zero", "adjustments: not zero"] and not report["ok"]


def test_v1_deductions_are_named():
    report = _compare(_export(_tx("t1", "pay_1"), deductions=("50.00",)), [_v2("pay_1")], ACCOUNTS)
    assert _payable(report)["reasons"] == ["V1 deductions: not zero"]
    _blocked(report, "unclassified", period="payable", payout=None)


@pytest.mark.parametrize("over, differs", [
    ({"payable": 8898}, ["parts"]),                                   # the figure is not the sum of its parts
    ({"eligible": 8800, "payable": 8800}, ["ledger_total"]),          # money neither paid nor held back by any rule
    ({"eligible": 9000, "payable": 9000}, ["ledger_total"]),          # more than the ledger holds
    ({"eligible": 9000, "payable": 9000, "due_at_once": False}, ["ledger_total"]),
    ({"creator_inr": 8900, "ledger_at": 8900, "eligible": 8900, "payable": 8900}, ["payable"])])  # V1 says 8899
def test_a_figure_that_does_not_reconcile_is_a_mismatch(over, differs):
    report = _one(**over)
    assert (_payable(report)["class"], _payable(report)["differs"]) == ("mismatch", differs)
    _blocked(report, "mismatch", period="payable", payout=None)


@pytest.mark.parametrize("figure", shadow.PAYABLE_FIGURES)
def test_a_missing_figure_is_never_zero(figure):
    report = _beside_a_clean_creator("active", {figure: None})
    row = _payable(report, "beta")
    assert row["class"] == "unclassified" and row["reasons"] == ["V2 has no payable figure"]
    assert "difference_inr_paise" not in row
    _blocked(report, "unclassified", period="payable", payout=None, creator="beta")


@pytest.mark.parametrize("over, reason", [
    ({"gate": ["monitor_stale", "evaluation_backlog"]}, "payout gate closed: monitor_stale, evaluation_backlog"),
    ({"gate": None}, "payout gate not readable"),
    ({"max_fee_bp": 1101}, "a fee above the 11 % ceiling"),
    ({"other_payable": True}, "another provider's money is payable; V1 has none"),
    ({"creator_inr": 9000}, "V2 ledger entries posted after the as-of time")])
def test_what_makes_the_figure_unreliable_blocks(over, reason):
    report = _one(**over)
    assert _payable(report)["class"] == "unclassified" and _payable(report)["reasons"] == [reason]
    _blocked(report, "unclassified", period="payable", payout=None)


def test_the_payable_is_cumulative_and_not_compared_with_one_v1_payout():
    """Two paid V1 periods of 8899 each; V2's one payable balance is 17798."""
    v1 = _periods_export(OCT, NOV)
    report = _compare(v1, _periods_v2(2), ACCOUNTS)
    assert len(v1["payouts"]) == 2 and report["ok"] and _payable(report)["class"] == "exact_match"
    half = _compare(v1, _periods_v2(2), ACCOUNTS, creator_inr=8899, ledger_at=8899, eligible=8899, payable=8899)
    assert _payable(half)["differs"] == ["payable"] and not half["ok"]


def test_an_fx_difference_both_rates_explain_is_explained_in_the_payable_too():
    report = _compare(_export(_usd()), [_usd_v2()], ACCOUNTS)
    row = _payable(report)
    assert row["class"] == "explained_difference" and report["ok"]
    assert row["difference_inr_paise"] == {"total": 456, "explained": 456, "unexplained": 0}


def test_a_creator_only_v2_knows_is_compared_with_nothing_and_an_excluded_one_is_not_compared():
    assert _payable(_beside_a_clean_creator(None, {}), "beta")["class"] == "exact_match"
    earned = dict.fromkeys(("creator_inr", "ledger_at", "eligible", "payable"), 5)
    assert _payable(_beside_a_clean_creator(None, earned), "beta")["differs"] == ["payable"]
    excluded = _beside_a_clean_creator("active", earned, beta="exclude")
    assert [p["creator"] for p in excluded["payable"]] == ["alpha"] and excluded["ok"]


def test_what_else_stops_a_payout_now_is_listed():
    assert _payable(_one(status="suspended", kyc_holds=["non_pan_kyc"]))["not_payable_now"] == [
        "creator suspended", "kyc: non_pan_kyc"]
    blocked = _compare(_export(_tx("t1", "pay_1")), [_v2("pay_1", withheld=["refund_pending"])], ACCOUNTS)
    assert _payable(blocked)["not_payable_now"] == ["a donation with an open payout block"] and not blocked["ok"]
    behind = _beside_a_clean_creator("active", {}, postings=[_posting("reversal_behind")])
    assert _payable(behind, "beta")["not_payable_now"] == ["the ledger is incomplete"]
    assert behind["not_checked_here"] == ["payout account missing or unverified",
                                          "account hold after changed settlement evidence",
                                          "payout safeguards not installed yet"]


def test_the_report_names_no_balance_and_no_held_amount():
    """Every figure has its own recognisable amount: none of them, and no sum of them, may be in the report."""
    figures = {"eligible": 7000001, "withheld": 600007, "reserved": 50021, "adjusted": 4001, "waived": 3001,
               "instructed_before": 2003, "creator_inr": 7700019, "ledger_at": 7700019}
    figures["payable"] = 7000001 - 50021 + 4001 - 2003
    net = "77000.19"
    v1 = _export(_tx("t1", "pay_1", amount="86517.07", net=net))
    report = _compare(v1, [_v2("pay_1", gross=8651707, creator=7700019)], ACCOUNTS, due_at_once=False, **figures)
    row = _payable(report)
    assert len(row["reasons"]) == 6 and row["differs"] == []  # all parts are there
    text = json.dumps([row, report["creators"], report["blocked"], report["v2_ledger"]])
    for name, amount in {**figures, "not due": 7700019 - 7000001 - 600007}.items():
        assert str(amount) not in text, name
    assert set(row["difference_inr_paise"].values()) == {0}


# ── the record of the read: as-of time, snapshot, input hashes ──

@pytest.mark.parametrize("value", ["", "yesterday", "2026-12-01", "2026-12-01T00:00:00"])
def test_an_as_of_without_an_offset_refuses(value, tmp_path, capsys):
    assert shadow.main(["--as-of", value, "--export", str(tmp_path)]) == 2
    assert "--as-of must be an ISO 8601 time with an offset" in capsys.readouterr().err


class _Conn:
    """Answers the reads of shadow.run in order and keeps the statements; no database."""
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def transaction(self):
        return contextlib.nullcontext()

    def cursor(self, **kw):
        return contextlib.nullcontext(self)

    def execute(self, query, params=None):
        self.calls.append((query, params))
        return self

    def fetchall(self):
        return self.answers.pop(0)


READ_AT = datetime.datetime(2026, 12, 2, tzinfo=datetime.timezone.utc)


def _run(as_of, creators=None):
    creators = [{"id": "s1", "read_at": READ_AT, "head": "0111", **_creator("alpha", 8899)}] if creators is None else creators
    conn = _Conn([_v2("pay_1")], creators, [], [])
    return conn, shadow.run(conn, _export(_tx("t1", "pay_1")), ACCOUNTS, as_of, {"creators.csv": "ab"})


def test_the_run_reads_the_figures_at_the_given_time_and_records_it():
    conn, report = _run(shadow._as_of("2026-12-02T05:30:00+05:30"))  # exactly the snapshot's time
    assert report["ok"] and report["inputs"] == {"creators.csv": "ab"} and report["v2_read"] == {
        "as_of": "2026-12-02T00:00:00+00:00", "read_at": "2026-12-02T00:00:00+00:00", "migration_head": "0111"}
    (params,) = [p for q, p in conn.calls if q is shadow.V2_CREATORS]
    assert params == {"as_of": READ_AT}
    assert "REPEATABLE READ, READ ONLY" in conn.calls[0][0] and len(conn.calls) == 5
    assert report["digest"] != _run(READ_AT - datetime.timedelta(seconds=1))[1]["digest"]


def test_a_future_as_of_and_an_empty_v2_refuse():
    with pytest.raises(shadow.InputError, match="in the future"):
        _run(READ_AT + datetime.timedelta(microseconds=1))
    with pytest.raises(shadow.InputError, match="no creator"):
        _run(READ_AT, creators=[])


def test_the_creator_read_calls_the_payout_calculation_itself_and_binds_only_the_as_of_time():
    query = PostgresQuery(Transformer())
    query.convert(shadow.V2_CREATORS, {"as_of": READ_AT})
    assert len(query.params) == 1 and b"%" not in query.query
    assert "public.ledger_payout_figures(s.id, %(as_of)s)" in shadow.V2_CREATORS


def test_every_input_file_is_hashed(tmp_path, monkeypatch, capsys):
    """The command passes the hash of each file it read; a run without a database ends in exit 2 after that."""
    _write(tmp_path, _export(_tx("t1", "pay_1")))
    (tmp_path / "ok.json").write_text(json.dumps(OWNER), encoding="utf-8")
    seen = {}
    monkeypatch.setattr(shadow.psycopg, "connect", lambda conninfo: contextlib.nullcontext(seen.setdefault("c", conninfo)))
    monkeypatch.setattr(shadow, "run", lambda conn, v1, inputs, as_of, files: seen.update(files) or {"ok": True})
    assert shadow.main([*AS_OF, "--export", str(tmp_path), "--owner-inputs", str(tmp_path / "ok.json")]) == 0
    assert "statement_timeout=120s" in seen.pop("c")
    assert seen == {"owner_inputs": hashlib.sha256((tmp_path / "ok.json").read_bytes()).hexdigest(),
                    **{f"{n}.csv": hashlib.sha256((tmp_path / f"{n}.csv").read_bytes()).hexdigest()
                       for n in shadow.V1_FILES}}
