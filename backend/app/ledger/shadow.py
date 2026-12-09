"""The read-only Supabase (V1) shadow comparison against the V2 shared ledger (Razorpay, shadow), for G5.
python -m app.ledger.shadow --export DIR --owner-inputs FILE
reads a V1 file export (DIR/<name>.csv, the G5 shape), the owner's inputs (FILE, below) and V2's ledger_entries as
hyperchat_readonly, prints one canonical JSON report with its sha256 digest, and exits 0 when the run is clean (every
compared creator-period is an exact match or an explained difference), 1 otherwise, 2 when the input is refused. It
never connects to Supabase, writes nothing anywhere and produces no payout figure. docs/operations/ledger-shadow-g5.md
lists the V1 fields it reads and what is still unverified.

Per creator and V1 payout period (a V1 transaction in no payout is in period "unpaid"; a V2 donation that no V1
transaction names is in period "v2_only"), each donation is joined on razorpay_payment_id = provider_payment_id and
lands in one class:
  exact_match           gross and creator share, net of reversals, in the payment currency's minor units and in INR
                        paise are equal, and so are the currency, the creator and the account
  explained_difference  a foreign donation (L-FX-1, owner 2026-12-05) whose currency, creator, account and payment-
                        currency figures are equal and whose INR figures differ only by the two conversions, fully
                        reconciled with zero residual: V1's amount_inr and net_amount_inr recompute exactly from one
                        rate V1's currency_rates lists (round(amount x rate, 2), round(net_amount x rate, 2)), and V2's
                        gross_inr and creator_inr recompute exactly from the donation's snapshotted (provisional ECB)
                        rate and the OD-L1 rule; the row carries that evidence (both rates, V2's rate id, the deltas)
  mismatch              any other difference: an INR figure, a foreign difference that does not reconcile (L-FX-1:
                        unexplained, so blocking), the currency, creator or account, or a payment id that V1 names on
                        more than one transaction (every copy: duplicate_in_v1)
  unclassified          what an open decision or missing evidence governs, with its reason: a partial refund V1 has
                        not settled (G5 3.6 item 3), payout deductions (L-ADJ-1), a payout with no linked transaction
                        (G5 3.6 item 5), a V1 transaction with no payment id (never joined), or a donation on one side only
A period is a mismatch if any donation is, else unclassified if anything is (or it has no matched donation), else an
explained difference if any donation is, else an exact match; a creator the owner excludes (L-FEE-2) is "excluded".
Every mismatch or unclassified creator-period is listed under "blocked" (it blocks that creator's payout for the
period); nothing else is. OD-L4 (owner 2026-12-05: two clean shadow periods, subject to G5): the V1 payout periods
(period_start..period_end) are listed in order with their status, a period is clean when every creator in it is clean
or excluded and at least one is compared, and "od_l4" counts the trailing run of clean periods that follow each other
without a gap (start = previous end + 1 day, provisional); it is met only when that run is at least 2 and the whole run
is clean (the "unpaid" and "v2_only" pseudo-periods have no dates, so they block through "ok", not the calendar).

The owner's inputs, FILE, are one JSON object; the run is refused while it, or anything in it, is missing or invalid:
  {"format": "hyperchat-shadow-owner-inputs/1",
   "l_acct_1": {"accounts": [{"label": "A", "key_id": "rzp_live_...", "live": true, "v2_account": "primary"},
                             {"label": "B", "key_id": "rzp_live_...", "live": false}]},
   "l_fee_2":  {"creators": [{"slug": "<V1 creator slug>", "decision": "keep" | "11" | "exclude"}]}}
  l_acct_1  every V1 Razorpay account label (A, B, C), its key id (rzp_live_/rzp_test_ + id; never a secret) and whether
            it is live; a live account names the V2 account it maps to. At least one is live. A V1 transaction on an
            account that is unlisted or not live refuses the run.
  l_fee_2   one entry per creator at a 0 % or 10 % platform fee (on the creator or on any transaction): keep (compared
            at its V1 rate), 11 (compared; V2's default 11 % then has to agree with V1's figures) or exclude (not
            compared: a test profile; its periods are "excluded"). A custom-rate creator with no entry, or an entry for
            a creator not at 0 % or 10 % in the export, refuses the run. No decision ever excuses a difference.
"""

import argparse
import csv
import datetime
import json
import pathlib
import re
import sys
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from app.ledger.check import ROLE, creator_share, with_digest

COMPARE_VERSION = "S1.1"
INPUTS_FORMAT = "hyperchat-shadow-owner-inputs/1"
# shortcut: provisional V1 column names from G5 (2026-12-03) section F.2, since no V1 payout export or reader exists in
# the repo; confirm them against the real export when it arrives (G5 3.6 item 1). A missing column refuses the run.
V1_FILES = {
    "creators": ("id", "slug", "platform_fee"),
    "transactions": ("id", "creator_id", "razorpay_payment_id", "razorpay_account", "currency", "amount", "net_amount",
                     "amount_inr", "net_amount_inr", "platform_fee", "status", "refunded_amount"),
    "payouts": ("id", "creator_id", "period_start", "period_end"),
    "payout_payments": ("payout_id", "transaction_id"),
    "payout_deductions": ("payout_id", "amount"),
    "currency_rates": ("currency", "rate"),
}
CUSTOM_FEES = (Decimal(0), Decimal(10))
FEE_DECISIONS = ("keep", "11", "exclude")
KEY_ID = re.compile(r"rzp_(live|test)_[A-Za-z0-9]{6,32}")
FIGURES = ("gross", "gross_inr", "creator", "creator_inr")
CLASSES = ("exact_match", "explained_difference", "mismatch", "unclassified", "excluded")
CLEAN = ("exact_match", "explained_difference", "excluded")
OD_L4_REQUIRED = 2


def _net(column: str, component: str) -> str:
    return (f"COALESCE(sum(CASE WHEN l.entry_kind = 'component_reversal' THEN -l.{column} ELSE l.{column} END) "
            f"FILTER (WHERE l.component = '{component}'), 0)::bigint")


# per V2 donation: gross and creator share net of the ledger's cumulative reversal (component_reversal is cumulative-
# posted as increments, so the sum of the rows is the net), and the snapshot the figures came from (max(): the rate and
# fee columns are NULL on reversal rows and equal on the allocation rows)
V2_ROWS = f"""
    SELECT l.provider_payment_id AS payment, l.donation_id::text AS donation, min(l.account) AS account,
           min(l.currency::text) AS currency, min(s.streamer_slug) AS slug, count(DISTINCT l.streamer_id) AS streamers,
           {_net('amount_minor', 'gross')} AS gross, {_net('amount_inr_paise', 'gross')} AS gross_inr,
           {_net('amount_minor', 'creator')} AS creator, {_net('amount_inr_paise', 'creator')} AS creator_inr,
           max(l.exchange_rate_inr) AS rate, max(l.exchange_rate_id) AS rate_id, max(l.fee_bp) AS fee_bp,
           max(l.tds_bp) AS tds_bp
    FROM public.ledger_entries l LEFT JOIN public.streamers s ON s.id = l.streamer_id
    WHERE l.component IN ('gross', 'creator')
      AND l.provider = 'razorpay'  -- 0083: V1 never took Stripe, so a Stripe posting has nothing to compare with
    GROUP BY l.provider_payment_id, l.donation_id
    ORDER BY l.provider_payment_id
"""


class InputError(Exception):
    """The input is refused: nothing is compared."""


def minor(value: str, where: str) -> int:
    """A V1 numeric(12,2) money string to exact minor units; never a float."""
    try:
        d = Decimal(value.strip())
    except (InvalidOperation, AttributeError):
        raise InputError(f"{where}: not a number: {value!r}") from None
    if not d.is_finite() or d.as_tuple().exponent < -2:
        raise InputError(f"{where}: not an amount with at most 2 decimals: {value!r}")
    return int(d * 100)


def _decimal(value: str, where: str) -> Decimal:
    try:
        d = Decimal(value.strip())
    except (InvalidOperation, AttributeError):
        raise InputError(f"{where}: not a number: {value!r}") from None
    if not d.is_finite():
        raise InputError(f"{where}: not a number: {value!r}")
    return d


def _date(value: str, where: str) -> datetime.date:
    try:  # shortcut: assumes V1 periods are plain dates with an inclusive end (G5 3.6 item 8); confirm on the export
        return datetime.date.fromisoformat(value.strip())
    except ValueError:
        raise InputError(f"{where}: not a YYYY-MM-DD date: {value!r}") from None


def read_export(directory: pathlib.Path) -> dict[str, list[dict]]:
    out = {}
    for name, columns in V1_FILES.items():
        path = directory / f"{name}.csv"
        if not path.is_file():
            raise InputError(f"missing export file {path.name}")
        with path.open(encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            missing = [c for c in columns if c not in (reader.fieldnames or ())]
            if missing:
                raise InputError(f"{path.name} lacks column(s) {', '.join(missing)}")
            out[name] = list(reader)
    return out


def _keys(obj, want: set, optional: set, where: str) -> dict:
    if not isinstance(obj, dict):
        raise InputError(f"owner inputs: {where} must be an object")
    if missing := sorted(want - obj.keys()):
        raise InputError(f"owner inputs: {where} lacks {', '.join(missing)}")
    if extra := sorted(obj.keys() - want - optional):
        raise InputError(f"owner inputs: {where} has unknown key(s) {', '.join(extra)}")
    return obj


def _text(value, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InputError(f"owner inputs: {where} must be a non-empty string")
    return value.strip()


def parse_owner_inputs(obj) -> dict:
    """The owner's L-ACCT-1 and L-FEE-2 inputs (format in the module docstring) as {"accounts": {label: V2 account},
    "fees": {slug: decision}}; anything missing, unknown or malformed refuses."""
    _keys(obj, {"format", "l_acct_1", "l_fee_2"}, set(), "the file")
    if obj["format"] != INPUTS_FORMAT:
        raise InputError(f"owner inputs: format must be {INPUTS_FORMAT!r}, got {obj['format']!r}")
    accounts, labels = {}, set()
    listed = _keys(obj["l_acct_1"], {"accounts"}, set(), "l_acct_1")["accounts"]
    if not isinstance(listed, list) or not listed:
        raise InputError("owner inputs: l_acct_1.accounts is empty (L-ACCT-1 is the owner's to supply)")
    for i, a in enumerate(listed):
        where = f"l_acct_1.accounts[{i}]"
        _keys(a, {"label", "key_id", "live"}, {"v2_account"}, where)
        label = _text(a["label"], f"{where}.label")
        if label in labels:
            raise InputError(f"owner inputs: account {label!r} is listed twice")
        labels.add(label)
        if not isinstance(a["key_id"], str) or not KEY_ID.fullmatch(a["key_id"].strip()):
            raise InputError(f"owner inputs: {where}.key_id must be a Razorpay key id (rzp_live_... or rzp_test_...), "
                             "never a secret")
        if not isinstance(a["live"], bool):
            raise InputError(f"owner inputs: {where}.live must be true or false")
        if a["live"]:
            accounts[label] = _text(a.get("v2_account"), f"{where}.v2_account (a live account)")
    if not accounts:
        raise InputError("owner inputs: l_acct_1 lists no live account")
    fees = {}
    listed = _keys(obj["l_fee_2"], {"creators"}, set(), "l_fee_2")["creators"]
    if not isinstance(listed, list):
        raise InputError("owner inputs: l_fee_2.creators must be a list")
    for i, c in enumerate(listed):
        where = f"l_fee_2.creators[{i}]"
        _keys(c, {"slug", "decision"}, set(), where)
        slug = _text(c["slug"], f"{where}.slug")
        if slug in fees:
            raise InputError(f"owner inputs: creator {slug!r} is listed twice in l_fee_2")
        if c["decision"] not in FEE_DECISIONS:
            raise InputError(f"owner inputs: {where}.decision must be one of {', '.join(FEE_DECISIONS)}")
        fees[slug] = c["decision"]
    return {"accounts": accounts, "fees": fees}


def load_owner_inputs(path: pathlib.Path | None) -> dict:
    if path is None:
        raise InputError("no owner inputs given (--owner-inputs): L-ACCT-1 and L-FEE-2 are the owner's to supply")
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise InputError(f"owner inputs file {path.name} does not exist") from None
    except (OSError, ValueError) as e:
        raise InputError(f"owner inputs file {path.name} is unreadable: {e}") from None
    return parse_owner_inputs(obj)


def _v1_figures(t: dict) -> dict:
    where = f"transactions id {t['id']}"
    if t["status"].strip() == "refunded":  # a full refund: V1 pays nothing for it
        return dict.fromkeys(FIGURES, 0)
    return {"gross": minor(t["amount"], where), "gross_inr": minor(t["amount_inr"], where),
            "creator": minor(t["net_amount"], where), "creator_inr": minor(t["net_amount_inr"], where)}


def _convert(amount_minor: int, rate: Decimal) -> int:
    """round(amount x rate, 2) as Postgres numeric rounds it (half away from zero), in paise."""
    return int((Decimal(amount_minor) / 100 * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) * 100)


def _reconcile_fx(want: dict, got: dict, v: dict, rates: list[Decimal]) -> dict | None:
    """L-FX-1: the evidence that each side's INR figures follow exactly from its own rate, or None (unexplained)."""
    v1_rate = next((r for r in rates if _convert(want["gross"], r) == want["gross_inr"]
                    and _convert(want["creator"], r) == want["creator_inr"]), None)
    if v1_rate is None or v["rate"] is None or v["fee_bp"] is None or v["tds_bp"] is None:
        return None
    v2_rate = Decimal(v["rate"])
    if (_convert(got["gross"], v2_rate) != got["gross_inr"]
            or creator_share(got["gross_inr"], v["fee_bp"], v["tds_bp"]) != got["creator_inr"]):
        return None
    return {"v1_rate": str(v1_rate), "v2_rate": str(v2_rate), "v2_rate_id": v["rate_id"],
            "v2_basis": "provisional ECB snapshot; settlement FX is recorded separately (NEW-L1, G4)",
            "delta_inr": {k: got[k] - want[k] for k in ("gross_inr", "creator_inr")}}


def _classify(t: dict, v: dict | None, slug: str, accounts: dict, rates: dict) -> dict:
    row = {"payment": t["razorpay_payment_id"], "v1_transaction": t["id"]}
    if v is None:
        return {**row, "class": "unclassified", "reason": "absent in the V2 ledger"}
    want, got = _v1_figures(t), {k: v[k] for k in FIGURES}
    row.update(donation=v["donation"], v1=want, v2=got)
    refund = t["refunded_amount"].strip()
    if refund and minor(refund, f"transactions id {t['id']}") and t["status"].strip() != "refunded":
        return {**row, "class": "unclassified", "reason": "partial refund before payout (G5 3.6 item 3)"}
    currency = t["currency"].strip().upper()
    # identity first: an FX explanation never covers a donation on another currency, creator or account
    differs = [k for k in ("gross", "creator") if want[k] != got[k]]
    if v["currency"] != currency:
        differs.append("currency")
    if v["slug"] != slug or v["streamers"] != 1:
        differs.append("creator_identity")
    if v["account"] != accounts[t["razorpay_account"].strip()]:
        differs.append("account")
    inr = [k for k in ("gross_inr", "creator_inr") if want[k] != got[k]]
    fx = _reconcile_fx(want, got, v, rates.get(currency, [])) if inr and currency != "INR" and not differs else None
    if inr and fx is None:
        differs += inr
    if differs:
        out = {**row, "class": "mismatch", "differs": differs}
        return {**out, "reason": "foreign difference not reconciled (L-FX-1)"} if currency != "INR" and inr else out
    return {**row, "class": "explained_difference", "fx": fx} if fx else {**row, "class": "exact_match"}


def _od_l4(periods: list[dict], ok: bool) -> dict:
    """The V1 payout periods in order, each clean or not, and the trailing run of adjacent clean periods."""
    by_range: dict[tuple, list[str]] = {}
    for b in periods:
        if b["range"] is not None:
            by_range.setdefault(b["range"], []).append(b["class"])
    calendar, run, prev_end = [], 0, None
    for (start, end), classes in sorted(by_range.items()):
        clean = all(c in CLEAN for c in classes) and any(c != "excluded" for c in classes)
        adjacent = prev_end is not None and start == prev_end + datetime.timedelta(days=1)
        run = (run + 1 if adjacent else 1) if clean else 0
        prev_end = end
        calendar.append({"period": f"{start}..{end}", "clean": clean, "creators": len(classes),
                         "blocked": sum(c not in CLEAN for c in classes)})
    return {"required": OD_L4_REQUIRED, "periods": calendar, "consecutive_clean": run,
            "met": ok and run >= OD_L4_REQUIRED}


def compare(v1: dict[str, list[dict]], v2_rows: list[dict], inputs: dict) -> dict:
    """The report body from the V1 export, V2's rows and the parsed owner inputs (pure: unit-tested without a database
    or files)."""
    accounts, fees = inputs["accounts"], inputs["fees"]
    unknown = sorted({t["razorpay_account"].strip() for t in v1["transactions"]} - accounts.keys())
    if unknown:
        raise InputError(f"V1 transactions name account(s) that are not live in the owner's list: {', '.join(unknown)} "
                         "(L-ACCT-1)")
    creators = {c["id"]: c["slug"].strip() for c in v1["creators"]}
    payouts = {p["id"]: p for p in v1["payouts"]}
    payout_of = {}
    for link in v1["payout_payments"]:
        if link["payout_id"] not in payouts:
            raise InputError(f"payout_payments names payout {link['payout_id']!r} that payouts.csv lacks")
        payout_of[link["transaction_id"]] = link["payout_id"]
    deducted = {d["payout_id"] for d in v1["payout_deductions"]
                if minor(d["amount"], f"payout_deductions payout {d['payout_id']}")}
    rates: dict[str, set] = {}
    for r in v1["currency_rates"]:
        currency = r["currency"].strip().upper()
        rates.setdefault(currency, set()).add(_decimal(r["rate"], f"currency_rates {currency}"))
    rates = {k: sorted(v) for k, v in rates.items()}
    v2 = {r["payment"]: r for r in v2_rows}

    def slug_of(creator_id: str) -> str:
        if creator_id not in creators:
            raise InputError(f"creator {creator_id!r} is not in creators.csv")
        return creators[creator_id]

    custom = {c["slug"].strip() for c in v1["creators"]
              if _decimal(c["platform_fee"], f"creator {c['id']} platform_fee") in CUSTOM_FEES}
    custom |= {slug_of(t["creator_id"]) for t in v1["transactions"]
               if _decimal(t["platform_fee"], f"transactions id {t['id']} platform_fee") in CUSTOM_FEES}
    if undecided := sorted(custom - fees.keys()):
        raise InputError(f"custom-rate creator(s) with no L-FEE-2 decision: {', '.join(undecided)}")
    if stray := sorted(fees.keys() - custom):  # a typo must never exclude an 11 % creator from the comparison
        raise InputError(f"L-FEE-2 names creator(s) not at a 0 % or 10 % fee in the export: {', '.join(stray)}")

    periods: dict[tuple[str, str], dict] = {}

    def period(slug: str, key: str) -> dict:
        span, label = None, key
        if key in payouts:
            where = f"payouts id {key}"
            span = (_date(payouts[key]["period_start"], where), _date(payouts[key]["period_end"], where))
            if span[1] < span[0]:
                raise InputError(f"{where}: the period ends before it starts")
            label = f"{span[0]}..{span[1]}"
        return periods.setdefault((slug, key), {"creator": slug, "period": label, "payout": key if key in payouts
                                                else None, "range": span, "donations": [], "notes": []})

    for p in v1["payouts"]:
        bucket = period(slug_of(p["creator_id"]), p["id"])
        if p["id"] in deducted:
            bucket["notes"].append("payout deductions, awaiting L-ADJ-1")
        if p["id"] not in payout_of.values():
            bucket["notes"].append("payout with no linked transaction (G5 3.6 item 5)")
    named = Counter(t["razorpay_payment_id"].strip() for t in v1["transactions"])
    for t in v1["transactions"]:
        slug = slug_of(t["creator_id"])
        payment = t["razorpay_payment_id"].strip()
        bucket = period(slug, payout_of.get(t["id"], "unpaid"))
        if not payment:  # never joined: a blank id would match nothing or, worse, anything
            row = {"payment": "", "v1_transaction": t["id"], "class": "unclassified", "reason": "no payment id in V1"}
        elif named[payment] > 1:  # V1 counted one payment more than once: no copy may pass as a clean match
            row = {"payment": payment, "v1_transaction": t["id"], "class": "mismatch", "differs": ["duplicate_in_v1"]}
        else:
            row = _classify({**t, "razorpay_payment_id": payment}, v2.get(payment), slug, accounts, rates)
        bucket["donations"].append(row)
    for payment, r in v2.items():
        if payment not in named:
            period(r["slug"] or "?", "v2_only")["donations"].append(
                {"payment": payment, "donation": r["donation"], "class": "unclassified",
                 "reason": "absent in the V1 export", "v2": {k: r[k] for k in FIGURES}})

    out = []
    for (slug, _), b in sorted(periods.items()):
        classes = {d["class"] for d in b["donations"]}
        b["class"] = ("excluded" if fees.get(slug) == "exclude"
                      else "mismatch" if "mismatch" in classes
                      else "unclassified" if b["notes"] or not classes or "unclassified" in classes
                      else "explained_difference" if "explained_difference" in classes else "exact_match")
        b["flags"] = [f"L-FEE-2: {fees[slug]}"] if slug in fees else []
        b["donations"].sort(key=lambda d: d["payment"])
        out.append(b)
    compared = [b for b in out if b["class"] != "excluded"]
    ok = bool(compared) and all(b["class"] in CLEAN for b in compared)
    od_l4 = _od_l4(out, ok)
    for b in out:
        del b["range"]
    return {"compare_version": COMPARE_VERSION, "mode": "shadow, read-only", "periods": out,
            "counts": {k: sum(b["class"] == k for b in out) for k in CLASSES},
            "blocked": [{k: b[k] for k in ("creator", "period", "payout", "class")} for b in out
                        if b["class"] not in CLEAN],
            "od_l4": od_l4, "ok": ok}


def run(conn: psycopg.Connection, v1: dict, inputs: dict) -> dict:
    """One read-only V2 read in one REPEATABLE READ snapshot, then the comparison."""
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        rows = cur.execute(V2_ROWS).fetchall()
    return with_digest(compare(v1, rows, inputs))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.ledger.shadow", description=__doc__.splitlines()[0])
    ap.add_argument("--export", required=True, type=pathlib.Path, help="directory of the V1 CSV export")
    ap.add_argument("--owner-inputs", type=pathlib.Path, help="the owner's L-ACCT-1 and L-FEE-2 JSON file")
    args = ap.parse_args(argv)
    try:
        inputs = load_owner_inputs(args.owner_inputs)
        v1 = read_export(args.export)
        from app.core.config import get_settings
        params = conninfo_to_dict(get_settings().db_conninfo())
        params.pop("password", None)  # peer authentication as the read-only role, as the ledger checker does
        params.update(user=ROLE, application_name="hyperchat-ledger-shadow")
        with psycopg.connect(make_conninfo(**params)) as conn:
            report = run(conn, v1, inputs)
    except InputError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, indent=1))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
