"""The read-only Supabase (V1) shadow comparison against the V2 shared ledger (Razorpay, shadow).
python -m app.ledger.shadow --export DIR --account LABEL=V2ACCOUNT [--account ...]
reads a V1 file export (DIR/<name>.csv, the G5 shape) and V2's ledger_entries as hyperchat_readonly, prints one
canonical JSON report with its sha256 digest, and exits 0 when every creator-period is an exact match, 1 otherwise, 2
when the input is refused. It never connects to Supabase, writes nothing anywhere and produces no payout figure.

Per creator and V1 payout period (a V1 transaction in no payout is in period "unpaid"; a V2 donation that no V1
transaction names is in period "v2_only"), each donation is joined on razorpay_payment_id = provider_payment_id and
lands in one class:
  exact_match   gross and creator share, net of reversals, in the payment currency's minor units and in INR paise
                are equal, and so are the creator and the account
  mismatch      an INR donation whose figures, creator or account differ, or a payment id that V1 names on more than
                one transaction (every copy: duplicate_in_v1)
  unclassified  what an open decision or missing evidence governs, with its reason: a foreign-currency difference
                (L-FX-1), a partial refund V1 has not settled (G5 3.6 item 3), payout deductions (L-ADJ-1), a payout
                with no linked transaction (G5 3.6 item 5), a V1 transaction with no payment id (never joined), or a
                donation on one side only
A period is a mismatch if any donation is, else unclassified if anything is (or it has no matched donation), else an
exact match. A creator at a 0 % or 10 % platform fee is flagged "custom rate, awaiting L-FEE-2" on top of its class,
never instead of it. The live account list is an input (L-ACCT-1): the run is refused when it is empty or a V1
transaction names an account it does not list.
"""

import argparse
import csv
import json
import pathlib
import sys
from collections import Counter
from decimal import Decimal, InvalidOperation

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from app.ledger.check import ROLE, with_digest

COMPARE_VERSION = "S1.0"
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
FIGURES = ("gross", "gross_inr", "creator", "creator_inr")
CLASSES = ("exact_match", "mismatch", "unclassified")


def _net(column: str, component: str) -> str:
    return (f"COALESCE(sum(CASE WHEN l.entry_kind = 'component_reversal' THEN -l.{column} ELSE l.{column} END) "
            f"FILTER (WHERE l.component = '{component}'), 0)::bigint")


# per V2 donation: gross and creator share net of the ledger's cumulative reversal (component_reversal is cumulative-
# posted as increments, so the sum of the rows is the net)
V2_ROWS = f"""
    SELECT l.provider_payment_id AS payment, l.donation_id::text AS donation, min(l.account) AS account,
           min(l.currency::text) AS currency, min(s.streamer_slug) AS slug, count(DISTINCT l.streamer_id) AS streamers,
           {_net('amount_minor', 'gross')} AS gross, {_net('amount_inr_paise', 'gross')} AS gross_inr,
           {_net('amount_minor', 'creator')} AS creator, {_net('amount_inr_paise', 'creator')} AS creator_inr
    FROM public.ledger_entries l LEFT JOIN public.streamers s ON s.id = l.streamer_id
    WHERE l.component IN ('gross', 'creator')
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


def _fee(value: str, where: str) -> Decimal:
    try:
        return Decimal(value.strip())
    except (InvalidOperation, AttributeError):
        raise InputError(f"{where}: platform_fee is not a number: {value!r}") from None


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


def parse_accounts(pairs: list[str]) -> dict[str, str]:
    accounts = {}
    for pair in pairs:
        label, sep, v2 = pair.partition("=")
        if not sep or not label.strip() or not v2.strip():
            raise InputError(f"--account wants LABEL=V2ACCOUNT, got {pair!r}")
        accounts[label.strip()] = v2.strip()
    if not accounts:
        raise InputError("no live account list given (L-ACCT-1 is open: the accounts are an input)")
    return accounts


def _v1_figures(t: dict) -> dict:
    where = f"transactions id {t['id']}"
    if t["status"].strip() == "refunded":  # a full refund: V1 pays nothing for it
        return dict.fromkeys(FIGURES, 0)
    return {"gross": minor(t["amount"], where), "gross_inr": minor(t["amount_inr"], where),
            "creator": minor(t["net_amount"], where), "creator_inr": minor(t["net_amount_inr"], where)}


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
    if (currency != "INR" or v["currency"] != "INR") and want != got:
        return {**row, "class": "unclassified", "reason": "foreign currency, awaiting L-FX-1",
                "v1_rates": rates.get(currency, [])}
    differs = [k for k in FIGURES if want[k] != got[k]]
    if v["slug"] != slug or v["streamers"] != 1:
        differs.append("creator")
    if v["account"] != accounts[t["razorpay_account"].strip()]:
        differs.append("account")
    return {**row, "class": "mismatch", "differs": differs} if differs else {**row, "class": "exact_match"}


def compare(v1: dict[str, list[dict]], v2_rows: list[dict], accounts: dict[str, str]) -> dict:
    """The report body from the V1 export and V2's rows (pure: unit-tested without a database or files)."""
    unknown = sorted({t["razorpay_account"].strip() for t in v1["transactions"]} - accounts.keys())
    if unknown:
        raise InputError(f"V1 transactions name account(s) not in the live list: {', '.join(unknown)} (L-ACCT-1)")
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
        rates.setdefault(r["currency"].strip().upper(), set()).add(r["rate"].strip())
    rates = {k: sorted(v) for k, v in rates.items()}
    v2 = {r["payment"]: r for r in v2_rows}

    def slug_of(creator_id: str) -> str:
        if creator_id not in creators:
            raise InputError(f"creator {creator_id!r} is not in creators.csv")
        return creators[creator_id]

    periods: dict[tuple[str, str], dict] = {}

    def period(slug: str, key: str) -> dict:
        label = (f"{payouts[key]['period_start'].strip()}..{payouts[key]['period_end'].strip()}" if key in payouts
                 else key)
        return periods.setdefault((slug, key), {"creator": slug, "period": label, "payout": key if key in payouts
                                                else None, "donations": [], "notes": []})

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

    custom = {c["slug"].strip() for c in v1["creators"] if _fee(c["platform_fee"], f"creator {c['id']}") in CUSTOM_FEES}
    custom |= {slug_of(t["creator_id"]) for t in v1["transactions"]
               if _fee(t["platform_fee"], f"transactions id {t['id']}") in CUSTOM_FEES}
    out = []
    for (slug, _), b in sorted(periods.items()):
        classes = {d["class"] for d in b["donations"]}
        b["class"] = ("mismatch" if "mismatch" in classes
                      else "exact_match" if classes == {"exact_match"} and not b["notes"] else "unclassified")
        b["flags"] = ["custom rate, awaiting L-FEE-2"] if slug in custom else []
        b["donations"].sort(key=lambda d: d["payment"])
        out.append(b)
    counts = {k: sum(b["class"] == k for b in out) for k in CLASSES}
    return {"compare_version": COMPARE_VERSION, "mode": "shadow, read-only", "periods": out, "counts": counts,
            "ok": bool(out) and counts["exact_match"] == len(out)}


def run(conn: psycopg.Connection, v1: dict, accounts: dict) -> dict:
    """One read-only V2 read in one REPEATABLE READ snapshot, then the comparison."""
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        rows = cur.execute(V2_ROWS).fetchall()
    return with_digest(compare(v1, rows, accounts))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.ledger.shadow", description=__doc__.splitlines()[0])
    ap.add_argument("--export", required=True, type=pathlib.Path, help="directory of the V1 CSV export")
    ap.add_argument("--account", action="append", default=[], help="LABEL=V2ACCOUNT, once per live V1 account")
    args = ap.parse_args(argv)
    try:
        accounts = parse_accounts(args.account)
        v1 = read_export(args.export)
        from app.core.config import get_settings
        params = conninfo_to_dict(get_settings().db_conninfo())
        params.pop("password", None)  # peer authentication as the read-only role, as the ledger checker does
        params.update(user=ROLE, application_name="hyperchat-ledger-shadow")
        with psycopg.connect(make_conninfo(**params)) as conn:
            report = run(conn, v1, accounts)
    except InputError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, indent=1))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
