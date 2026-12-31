"""The read-only Supabase (V1) shadow comparison against the V2 shared ledger (Razorpay, shadow), for G5.
python -m app.ledger.shadow --export DIR --owner-inputs FILE --as-of TIME
reads a V1 file export (DIR/<name>.csv, the G5 shape), the owner's inputs (FILE, below) and V2's ledger_entries as
hyperchat_readonly, prints one canonical JSON report with its sha256 digest, and exits 0 when the run is clean (every
compared creator-period is an exact match or an explained difference), 1 otherwise, 2 without any report when the input
is refused or the database cannot be read. It
never connects to Supabase, writes nothing anywhere and prints no payout figure. docs/operations/ledger-shadow-g5.md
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
                        unexplained, so blocking), the currency, creator or account, the amount reversed (V1's refund
                        against V2's applied refunds and lost disputes), a payment id that V1 names on more than one
                        transaction (every copy: duplicate_in_v1), or a donation V1 linked to more than one payout
                        (paid_twice_in_v1) or to another creator's payout (payout_creator)
  unclassified          what an open decision or missing evidence governs, with its reason: a partial refund V1 has
                        not settled (G5 3.6 item 3), payout deductions (L-ADJ-1), a payout with no linked transaction
                        (G5 3.6 item 5), a V1 transaction with no payment id (never joined), a donation on one side
                        only, or one V2 withholds (a payment_payout_blocks row: an open dispute, a pending refund, a
                        PAY-15 hold, unevaluated evidence), because V1 records no dispute or hold to compare it with
Each V1 payout's own total is checked as well: net_amount = its linked donations' net_amount_inr less its deductions,
or the period is a mismatch (payout_total). A total that fits only with the donations refunded since counted in full is
unclassified: V1 paid money it never recovered (OD-L3). Only 'paid' and 'draft' payouts are known; another status, or a
link to a transaction the export lacks, is unclassified.
A period is a mismatch if any donation or its total is, else unclassified if anything is (or it has no matched
donation), else an explained difference if any donation is, else an exact match; a creator the owner excludes (L-FEE-2)
is "excluded".
Every mismatch or unclassified creator-period is listed under "blocked" (it blocks that creator's payout for the
period). "creators" compares what no donation shows, one row for EVERY creator of either system that the owner did not
exclude, also one with no donation or payout: incomplete V2 ledger data (below), the balance (V2's razorpay creator
total, summed on its own, against V1's, where a difference no listed donation carries is a mismatch; V2 adjustments are
unclassified, L-ADJ-1), an unvoided V2 payout instruction (unclassified: V1 still pays this creator, so the same money
would be instructed twice) and the payout restrictions (V2: creator not active or an open KYC payout hold; V1: creator
status not 'active'; on one side only is a mismatch, on both is unclassified). A creator only one system has is always
in "one_system": unclassified with the facts when it has a donation (also one the ledger lacks), a payout, a balance, an
adjustment, an instruction or a restriction, else "one_system_idle", which is reported but does not block. A creator
that is not clean is listed under "blocked" too, with the period "creator". Only differences are printed, never a
balance or a payout figure.
"payable" (gate P-9 item 5) checks V2's payable balance, ledger_payout_figures(creator, TIME) itself and no second copy
of it, for every V2 creator the owner did not exclude. It is cumulative, so it is compared with ALL of V1's creator
shares, never with one V1 payout: payable plus what V2 instructed before, against V1's shares less its deductions. Each
part that V1 has no counterpart for is named "not zero" (never its amount) and makes the creator unclassified, so parts
that cancel out still show: withheld (a hold, an open dispute, not approved, no final rate yet), not due (holdback or a closed provider rule), creator reserve, adjustments, fee
waivers, V1 deductions, instructed before, a negative balance (carry-forward), and another provider's payable money. A
mismatch is: a figure whose parts do not add up, ledger money that the figure neither pays nor withholds although the
rule in force holds nothing back (or a figure above the ledger), or a difference from V1 that FX does not explain. A
missing figure, a closed payout gate, a fee above the 11 % ceiling and an entry posted after TIME are unclassified. A
creator that is not clean is under "blocked" with the period "payable". "not_payable_now" says what else stops a payout
at the moment; "not_checked_here" what this tool cannot see.
TIME (ISO 8601 with an offset, not in the future) must be the moment the V1 export was cut at: the export has no known
transaction time, so it is always compared whole. "v2_read" records TIME, the snapshot's time and the migration head,
"inputs" the sha256 of every input file.
"v2_ledger" separates a genuine zero from missing data: every paid V2 donation, Razorpay or Stripe, whose ledger
entries are missing, behind PAY-15, held or invalid is listed by creator, provider, state and donation id
(POSTING_STATES says which states are incomplete). "zero_creators" are only those with nothing missing and no net
balance of either provider. Stripe amounts are not compared (V1 never took Stripe). ANY incomplete donation, also of a
creator the owner excluded or V1 does not know, makes the whole run not ok (exit 1), and no period counts toward
OD-L4.
OD-L4 (owner 2026-12-05: two clean shadow periods, subject to G5): the V1 payout periods
(period_start..period_end) are listed in order with their status, a period is clean when every creator in it is clean
or excluded and at least one is compared, and "od_l4" counts the trailing run of clean periods that follow each other
without a gap (start = previous end + 1 day, provisional; a clean period with a draft payout is not over, so it neither
counts nor breaks the run); it is met only when that run is at least 2 and the whole run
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
import hashlib
import json
import pathlib
import re
import sys
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from app.ledger import check
from app.ledger.check import ROLE, creator_share, with_digest

COMPARE_VERSION = "S1.4"
INPUTS_FORMAT = "hyperchat-shadow-owner-inputs/1"
# shortcut: provisional V1 column names from G5 (2026-12-03) section F.2, since no V1 payout export or reader exists in
# the repo; confirm them against the real export when it arrives (G5 3.6 item 1). A missing column refuses the run.
V1_FILES = {
    "creators": ("id", "slug", "platform_fee", "status"),
    "transactions": ("id", "creator_id", "razorpay_payment_id", "razorpay_account", "currency", "amount", "net_amount",
                     "amount_inr", "net_amount_inr", "platform_fee", "status", "refunded_amount"),
    "payouts": ("id", "creator_id", "period_start", "period_end", "status", "net_amount"),
    "payout_payments": ("payout_id", "transaction_id"),
    "payout_deductions": ("payout_id", "amount"),
    "currency_rates": ("currency", "rate"),
}
CUSTOM_FEES = (Decimal(0), Decimal(10))
FEE_DECISIONS = ("keep", "11", "exclude")
KEY_ID = re.compile(r"rzp_(live|test)_[A-Za-z0-9]{6,32}")
FIGURES = ("gross", "gross_inr", "creator", "creator_inr")
PAYABLE_FIGURES = ("eligible", "reserved", "withheld", "adjusted", "waived", "instructed_before", "payable", "ledger_at")
CLASSES = ("exact_match", "explained_difference", "mismatch", "unclassified", "excluded")
CLEAN = ("exact_match", "explained_difference", "excluded")
IDLE = "one_system_idle"  # a creator only one system has, with nothing to compare: reported, never blocking
OD_L4_REQUIRED = 2
FEE_CEILING_BP = 1100  # 0075: the payout build blocks a creator above it
STATEMENT_TIMEOUT = "120s"  # a long read must not hold up a migration; a timeout ends the run without a report
# the read-only role may not run 0122's account-hold function or 0123's check of the payout safeguards
NOT_CHECKED_HERE = ("payout account missing or unverified", "account hold after changed settlement evidence",
                    "payout safeguards not installed yet")
PAYOUT_STATUSES = ("paid", "draft")  # G5 3.6 item 8; any other is unclassified


def _net(column: str, component: str) -> str:
    return (f"COALESCE(sum(CASE WHEN l.entry_kind = 'component_reversal' THEN -l.{column} ELSE l.{column} END) "
            f"FILTER (WHERE l.component = '{component}' AND l.entry_kind <> 'held_move'), 0)::bigint")


# per V2 donation: gross and creator share net of the ledger's cumulative reversal (component_reversal is cumulative-
# posted as increments, so the sum of the rows is the net), and the snapshot the figures came from (max(): the rate and
# fee columns are NULL on reversal rows and equal on the allocation rows)
V2_ROWS = f"""
    SELECT l.provider_payment_id AS payment, l.donation_id::text AS donation, min(l.account) AS account,
           min(l.currency::text) AS currency, min(s.streamer_slug) AS slug, count(DISTINCT l.streamer_id) AS streamers,
           {_net('amount_minor', 'gross')} AS gross, {_net('amount_inr_paise', 'gross')} AS gross_inr,
           {_net('amount_minor', 'creator')} AS creator, {_net('amount_inr_paise', 'creator')} AS creator_inr,
           COALESCE((SELECT r.applied_reversed_paise FROM public.donation_reversals r
                     WHERE r.donation_id = l.donation_id), 0) AS reversed,
           ARRAY(SELECT DISTINCT b.reason FROM public.payment_payout_blocks b WHERE b.donation_id = l.donation_id
                 ORDER BY 1) AS withheld,
           -- 0122: once the shares are final the INR figures follow the evidenced rate, not the snapshot
           COALESCE(max(f.actual_rate), max(l.exchange_rate_inr)) AS rate, count(f.id) > 0 AS final,
           CASE WHEN count(f.id) = 0 THEN max(l.exchange_rate_id) END AS rate_id, max(l.fee_bp) AS fee_bp,
           max(l.tds_bp) AS tds_bp
    FROM public.ledger_entries l LEFT JOIN public.streamers s ON s.id = l.streamer_id
    LEFT JOIN (public.ledger_fx_share_settlements sh JOIN public.ledger_fx_settlements f ON f.id = sh.settlement_id)
        ON sh.donation_id = l.donation_id
    WHERE l.component IN ('gross', 'creator')
      AND l.provider = 'razorpay'  -- 0083: V1 never took Stripe, so a Stripe posting has nothing to compare with
    GROUP BY l.provider_payment_id, l.donation_id
    ORDER BY l.provider_payment_id
"""

# per V2 creator: the ledger total on its own (not from V2_ROWS, so a donation lost there shows), what stops a payout, and
# the payout calculation's own figures at as_of. ledger_at is their control sum: the function's time cut and none of its
# other conditions. LEFT JOIN: a creator without a figure stays in the list and is never read as zero
V2_CREATORS = f"""
    SELECT s.id::text AS id, s.streamer_slug AS slug, s.status,
           ARRAY(SELECT h.reason FROM public.kyc_payout_holds h WHERE h.user_id = s.user_id AND h.cleared_at IS NULL
                 ORDER BY 1) AS kyc_holds,
           (SELECT {_net('amount_inr_paise', 'creator')} FROM public.ledger_entries l
            WHERE l.streamer_id = s.id AND l.provider = 'razorpay') AS creator_inr,
           -- never compared with V1, but a creator who has it is no zero
           (SELECT {_net('amount_inr_paise', 'creator')} FROM public.ledger_entries l
            WHERE l.streamer_id = s.id AND l.provider <> 'razorpay') AS other_inr,
           (SELECT count(*) FROM public.ledger_adjustments a WHERE a.streamer_id = s.id) AS adjustments,
           (SELECT count(*) FROM public.ledger_payout_instructions i
            WHERE i.streamer_id = s.id AND i.outcome = 'instructed' AND NOT EXISTS
                  (SELECT 1 FROM public.ledger_payout_instruction_voids v WHERE v.instruction_id = i.id)) AS instructed,
           f.o_eligible_net AS eligible, f.o_reserved AS reserved, f.o_held AS withheld, f.o_adjustments AS adjusted,
           f.o_waived AS waived, f.o_instructed_before AS instructed_before, f.o_balance AS payable,
           f.o_max_fee_bp AS max_fee_bp,
           (SELECT {_net('amount_inr_paise', 'creator')} FROM public.ledger_entries l
            WHERE l.streamer_id = s.id AND l.provider = 'razorpay' AND l.posted_at <= %(as_of)s) AS ledger_at,
           (SELECT r.payable AND NOT r.requires_funds_control AND r.holdback_days = 0 FROM public.ledger_payout_rules r
            WHERE r.id = (f.o_rules ->> 'razorpay')::bigint) AS due_at_once,
           EXISTS (SELECT 1 FROM public.ledger_payout_rules r JOIN jsonb_each_text(f.o_rules) x ON x.value::bigint = r.id
                   WHERE x.key <> 'razorpay' AND r.payable AND NOT r.requires_funds_control) AS other_payable,
           (SELECT g.reasons FROM public.payment_payout_gate() g WHERE g.provider = 'razorpay') AS gate,
           now() AS read_at, (SELECT string_agg(version_num, ',') FROM public.alembic_version) AS head
    FROM public.streamers s LEFT JOIN LATERAL public.ledger_payout_figures(s.id, %(as_of)s) f ON true
    ORDER BY s.streamer_slug
"""

# every paid V2 donation, of any provider, with no recognition in the ledger. behind: app.ledger.check's own rule (its
# poster has not posted it, or refused it); otherwise no poster takes it (wrong account, no order, payment or intent id)
V2_NOT_POSTED = f"""
    SELECT d.id::text AS donation, d.streamer_id::text AS streamer_id, d.payment_provider AS provider,
           d.id IN (SELECT d.id {check.UNRECOGNIZED_DONATIONS}) AS behind
    FROM public.donations d
    WHERE d.payment_status = 'success' AND d.legacy_source_table IS NULL
      AND NOT EXISTS (SELECT 1 FROM public.ledger_entries l
                      WHERE l.donation_id = d.id AND l.entry_kind = 'gross_recognized')
    ORDER BY d.id
"""

# posting state -> whether the ledger's figures for the donation are complete
POSTING_STATES = {
    "not_posted": False,        # paid, but the ledger has no recognition: the poster has not run, or refused it
    "outside_poster_scope": False,  # paid, but without the account or an id its poster needs: never posted
    "reversal_behind": False,   # PAY-15 changed the reversal and the ledger has not followed (or refused to)
    "held_behind": False,       # PAY-15 holds it and the ledger's reversal is not the applied one
    "invalid": False,           # its entries break a rule of app.ledger.check (L1 to L4, L6, L7)
    "held": True,               # PAY-15 holds it; the ledger equals what PAY-15 applied (the payout is withheld)
}


def posting_states(not_posted: list[dict], ledger_rows: list[dict], slugs: dict[str, str]) -> list[dict]:
    """[{creator, provider, donation, state}] of every V2 donation, of any provider, that is incomplete or held in the ledger."""
    out = [(r["streamer_id"], r["provider"], r["donation"], "not_posted" if r["behind"] else "outside_poster_scope")
           for r in not_posted]
    for r in ledger_rows:
        l3 = check._l3(r)
        state = ("invalid" if l3 == "violation" or r["imported"]
                 or not all(rule(r) for rule in (check._l1, check._l2, check._l4, check._l7))
                 else {"behind": "reversal_behind", "held": "held_behind"}[l3] if l3
                 else "held" if r["pay15_hold"] is not None else None)
        if state:
            out.append((r["streamer_id"], r["provider"], str(r["donation_id"]), state))
    return [{"creator": slugs.get(s, "?"), "provider": p, "donation": d, "state": state} for s, p, d, state in out]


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
            "v2_basis": ("evidenced settlement rate (0122)" if v["final"] else
                         "provisional ECB snapshot; settlement FX is recorded separately (NEW-L1, G4)"),
            "delta_inr": {k: got[k] - want[k] for k in ("gross_inr", "creator_inr")}}


def _classify(t: dict, v: dict | None, slug: str, accounts: dict, rates: dict) -> dict:
    row = {"payment": t["razorpay_payment_id"], "v1_transaction": t["id"]}
    if v is None:
        return {**row, "class": "unclassified", "reason": "absent in the V2 ledger"}
    want, got = _v1_figures(t), {k: v[k] for k in FIGURES}
    row.update(donation=v["donation"], v1=want, v2=got)
    where, full = f"transactions id {t['id']}", t["status"].strip() == "refunded"
    refunded = minor(t["refunded_amount"].strip() or "0", where) or (minor(t["amount"], where) if full else 0)
    if refunded != v["reversed"]:
        return {**row, "class": "mismatch", "differs": ["reversed"], "reversed": {"v1": refunded, "v2": v["reversed"]}}
    if refunded and not full:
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
    if v["withheld"]:
        return {**row, "class": "unclassified", "withheld": v["withheld"],
                "reason": "V2 withholds this donation; V1 records no dispute or hold"}
    return {**row, "class": "explained_difference", "fx": fx} if fx else {**row, "class": "exact_match"}


def _check_total(bucket: dict, payout: dict, linked: list[dict], deducted: int) -> None:
    """A V1 payout's net_amount against its linked donations: a difference is a mismatch, whatever the donations say."""
    paid = minor(payout["net_amount"], f"payouts id {payout['id']}")
    net = sum(_v1_figures(t)["creator_inr"] for t in linked) - deducted
    if paid == net:
        return
    unrecovered = sum(minor(t["net_amount_inr"], f"transactions id {t['id']}") for t in linked
                      if t["status"].strip() == "refunded")
    if paid == net + unrecovered:
        bucket["notes"].append("V1 paid a donation refunded since and never recovered it (OD-L3)")
    else:
        bucket["differs"] = ["payout_total"]


def _compare_creator(slug: str, v1_status: str | None, v1_total: int, explained: int, listed: int,
                     v2: dict | None, has_periods: bool, incomplete: Counter) -> dict:
    """One creator beyond its donations: the balance control, donations the V2 ledger lacks, V2 adjustments and
    instructions, and restrictions."""
    differs, reasons, held = [], [], []
    if v2 is not None:
        reasons += [f"incomplete V2 ledger data: {n} {provider} donation(s) {state}"
                    for (provider, state), n in sorted(incomplete.items())]
        if v2["adjustments"]:
            reasons.append("V2 ledger adjustments, awaiting L-ADJ-1")
        if v2["instructed"]:
            reasons.append("an unvoided V2 payout instruction"
                           + (" for a creator V1 still pays" if v1_status is not None else ""))
        held = [f"creator {v2['status']}"] if v2["status"] != "active" else []
        held += [f"kyc: {reason}" for reason in v2["kyc_holds"]]
    if v1_status is None or v2 is None:
        if has_periods:
            reasons.append("donations or payouts")
        if v2 is not None and v2["creator_inr"]:
            reasons.append("a V2 ledger balance")
        if held or v1_status not in (None, "active"):
            reasons.append("a payout restriction")
        return {"creator": slug, "class": "unclassified" if reasons else IDLE,
                "reasons": [f"not a {'V1' if v1_status is None else 'V2'} creator", *reasons],
                "restrictions": {"v1_status": v1_status, "v2": held}}
    difference, unattributed = v2["creator_inr"] - v1_total, v2["creator_inr"] - listed
    if unattributed:
        differs.append("balance")
    if bool(held) != (v1_status != "active"):
        differs.append("restriction")
    elif held:
        reasons.append("restricted on both sides; the reasons cannot be compared")
    return {"creator": slug, "differs": differs, "reasons": reasons,
            "restrictions": {"v1_status": v1_status, "v2": held},
            "class": "mismatch" if differs else "unclassified" if reasons
            else "explained_difference" if explained else "exact_match",
            # creator_inr, V2 minus V1: explained by FX, carried by the blocked donations, and by no listed donation
            "balance_difference_inr_paise": {"total": difference, "explained": explained, "unattributed": unattributed,
                                             "blocked_donations": difference - explained - unattributed}}


def _compare_payable(v2: dict, v1_total: int, v1_deducted: int, explained: int, incomplete: Counter,
                     open_blocks: bool) -> dict:
    """V2's payable balance of one creator against V1 (gate P-9 item 5; the rules are in the module docstring)."""
    row = {"creator": v2["slug"], "differs": [], "reasons": []}
    now = [f"creator {v2['status']}"] if v2["status"] != "active" else []
    now += [f"kyc: {reason}" for reason in v2["kyc_holds"]]
    now += ["the ledger is incomplete"] if incomplete else []
    now += ["a donation with an open payout block"] if open_blocks else []
    if v2["gate"] is None or v2["gate"]:
        row["reasons"].append("payout gate " + (f"closed: {', '.join(v2['gate'])}" if v2["gate"] else "not readable"))
    if any(v2[k] is None for k in PAYABLE_FIGURES):
        row["reasons"].append("V2 has no payable figure")
        return {**row, "class": "unclassified", "not_payable_now": now}
    not_due = v2["ledger_at"] - v2["eligible"] - v2["withheld"]
    if v2["payable"] != v2["eligible"] - v2["reserved"] + v2["adjusted"] - v2["instructed_before"]:
        row["differs"].append("parts")
    if v2["other_payable"]:  # the figure sums every provider, so it cannot be set against Razorpay's ledger alone
        row["reasons"].append("another provider's money is payable; V1 has none")
    elif not_due < 0 or (not_due and v2["due_at_once"]):
        row["differs"].append("ledger_total")
    parts = {"withheld": v2["withheld"], "not due": not_due if not v2["other_payable"] else 0,
             "creator reserve": v2["reserved"], "adjustments": v2["adjusted"], "fee waivers": v2["waived"],
             "V1 deductions": v1_deducted, "instructed before": v2["instructed_before"],
             "carry-forward": min(v2["payable"], 0)}
    row["reasons"] += [f"{name}: not zero" for name, amount in parts.items() if amount]
    if (v2["max_fee_bp"] or 0) > FEE_CEILING_BP:
        row["reasons"].append("a fee above the 11 % ceiling")
    if v2["creator_inr"] != v2["ledger_at"]:
        row["reasons"].append("V2 ledger entries posted after the as-of time")
    # (payable + instructed before) - (V1's shares - its deductions), less the parts named above: printed with them it
    # would reveal a withheld or reserved amount
    difference = v2["ledger_at"] - v1_total
    if difference != explained:
        row["differs"].append("payable")
    return {**row, "not_payable_now": now,
            "class": "mismatch" if row["differs"] else "unclassified" if row["reasons"]
            else "explained_difference" if explained else "exact_match",
            "difference_inr_paise": {"total": difference, "explained": explained,
                                     "unexplained": difference - explained}}


def _od_l4(periods: list[dict], ok: bool, complete: bool) -> dict:
    """The V1 payout periods in order, each clean or not, and the trailing run of adjacent clean periods. None is clean
    while any V2 ledger data is incomplete: a missing donation has no V1 period to block."""
    by_range: dict[tuple, list[dict]] = {}
    for b in periods:
        if b["range"] is not None:
            by_range.setdefault(b["range"], []).append(b)
    calendar, run, prev_end = [], 0, None
    for (start, end), buckets in sorted(by_range.items()):
        classes = [b["class"] for b in buckets]
        paid = all(b["status"] == "paid" for b in buckets if b["class"] != "excluded")
        clean = complete and all(c in CLEAN for c in classes) and any(c != "excluded" for c in classes)
        adjacent = prev_end is not None and start == prev_end + datetime.timedelta(days=1)
        if paid or not clean:
            run = (run + 1 if adjacent else 1) if clean else 0
            prev_end = end
        calendar.append({"period": f"{start}..{end}", "clean": clean, "paid": paid, "creators": len(classes),
                         "blocked": sum(c not in CLEAN for c in classes)})
    return {"required": OD_L4_REQUIRED, "periods": calendar, "consecutive_clean": run,
            "met": ok and run >= OD_L4_REQUIRED}


def compare(v1: dict[str, list[dict]], v2_rows: list[dict], v2_creators: list[dict], inputs: dict,
            postings: list[dict]) -> dict:
    """The report body from the V1 export, V2's donation and creator rows, the parsed owner inputs and V2's posting
    states (pure: unit-tested without a database or files)."""
    accounts, fees = inputs["accounts"], inputs["fees"]
    unknown = sorted({t["razorpay_account"].strip() for t in v1["transactions"]} - accounts.keys())
    if unknown:
        raise InputError(f"V1 transactions name account(s) that are not live in the owner's list: {', '.join(unknown)} "
                         "(L-ACCT-1)")
    creators = {c["id"]: c["slug"].strip() for c in v1["creators"]}
    if twice := sorted(s for s, n in Counter(creators.values()).items() if n > 1):
        raise InputError(f"creators.csv names creator slug(s) more than once: {', '.join(twice)}")
    payouts = {p["id"]: p for p in v1["payouts"]}
    transactions = {t["id"]: t for t in v1["transactions"]}
    payouts_of: dict[str, list[str]] = {}
    linked: dict[str, list[dict]] = {p: [] for p in payouts}
    unknown_links = set()
    for link in v1["payout_payments"]:
        if link["payout_id"] not in payouts:
            raise InputError(f"payout_payments names payout {link['payout_id']!r} that payouts.csv lacks")
        if link["transaction_id"] not in transactions:
            unknown_links.add(link["payout_id"])
            continue
        payouts_of.setdefault(link["transaction_id"], []).append(link["payout_id"])
        linked[link["payout_id"]].append(transactions[link["transaction_id"]])
    deductions: dict[str, list[int]] = {}
    for d in v1["payout_deductions"]:
        if amount := minor(d["amount"], f"payout_deductions payout {d['payout_id']}"):
            deductions.setdefault(d["payout_id"], []).append(amount)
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
                                                else None, "status": payouts[key]["status"].strip().lower()
                                                if key in payouts else None, "range": span, "donations": [],
                                                "differs": [], "notes": []})

    for p in v1["payouts"]:
        bucket = period(slug_of(p["creator_id"]), p["id"])
        if bucket["status"] not in PAYOUT_STATUSES:
            bucket["notes"].append(f"payout status {bucket['status']!r} is not known (G5 3.6 item 8)")
        if p["id"] in deductions:
            bucket["notes"].append("payout deductions, awaiting L-ADJ-1")
        if p["id"] in unknown_links:
            bucket["notes"].append("payout linked to a transaction the export lacks")
        elif not linked[p["id"]]:
            bucket["notes"].append("payout with no linked transaction (G5 3.6 item 5)")
        else:
            _check_total(bucket, p, linked[p["id"]], sum(deductions.get(p["id"], [])))
        if any(t["creator_id"] != p["creator_id"] for t in linked[p["id"]]):
            bucket["differs"].append("payout_creator")
    named = Counter(t["razorpay_payment_id"].strip() for t in v1["transactions"])
    v1_total, explained, listed = Counter(), Counter(), Counter()
    for t in v1["transactions"]:
        slug = slug_of(t["creator_id"])
        payment = t["razorpay_payment_id"].strip()
        paid_by = payouts_of.get(t["id"], [])
        v1_total[slug] += _v1_figures(t)["creator_inr"]
        if not payment:  # never joined: a blank id would match nothing or, worse, anything
            row = {"payment": "", "v1_transaction": t["id"], "class": "unclassified", "reason": "no payment id in V1"}
        elif named[payment] > 1:  # V1 counted one payment more than once: no copy may pass as a clean match
            row = {"payment": payment, "v1_transaction": t["id"], "class": "mismatch", "differs": ["duplicate_in_v1"]}
        else:
            row = _classify({**t, "razorpay_payment_id": payment}, v2.get(payment), slug, accounts, rates)
        wrong = ["paid_twice_in_v1"] if len(paid_by) > 1 else []
        if any(payouts[p]["creator_id"] != t["creator_id"] for p in paid_by):
            wrong.append("payout_creator")
        if wrong:
            row = {**row, "class": "mismatch", "differs": row.get("differs", []) + wrong}
        if row["class"] == "explained_difference":
            explained[slug] += row["fx"]["delta_inr"]["creator_inr"]
        for key in dict.fromkeys(paid_by or ["unpaid"]):
            period(slug, key)["donations"].append(row)
    for payment, r in v2.items():
        listed[r["slug"]] += r["creator_inr"]
        if payment not in named:
            period(r["slug"] or "?", "v2_only")["donations"].append(
                {"payment": payment, "donation": r["donation"], "class": "unclassified",
                 "reason": "absent in the V1 export", "v2": {k: r[k] for k in FIGURES}})

    out = []
    for (slug, _), b in sorted(periods.items()):
        classes = {d["class"] for d in b["donations"]}
        b["class"] = ("excluded" if fees.get(slug) == "exclude"
                      else "mismatch" if b["differs"] or "mismatch" in classes
                      else "unclassified" if b["notes"] or not classes or "unclassified" in classes
                      else "explained_difference" if "explained_difference" in classes else "exact_match")
        b["flags"] = [f"L-FEE-2: {fees[slug]}"] if slug in fees else []
        b["donations"].sort(key=lambda d: d["payment"])
        out.append(b)
    compared = [b for b in out if b["class"] != "excluded"]
    v1_status = {c["slug"].strip(): c["status"].strip().lower() for c in v1["creators"]}
    v2_by_slug = {c["slug"]: c for c in v2_creators}
    has_periods = {b["creator"] for b in out}
    states: dict[tuple[str, str, str], list[str]] = {}
    for p in postings:
        states.setdefault((p["creator"], p["provider"], p["state"]), []).append(p["donation"])
    incomplete: dict[str, Counter] = {}
    for (slug, provider, state), ids in states.items():
        if not POSTING_STATES[state]:
            incomplete.setdefault(slug, Counter())[provider, state] = len(ids)
    every = [_compare_creator(s, v1_status.get(s), v1_total[s], explained[s], listed[s], v2_by_slug.get(s),
                              s in has_periods, incomplete.get(s, Counter()))
             for s in sorted(has_periods | v1_status.keys() | v2_by_slug.keys()) if fees.get(s) != "exclude"]
    blocked = [{k: b[k] for k in ("creator", "period", "payout", "class")} for b in out if b["class"] not in CLEAN]
    blocked += [{"creator": c["creator"], "period": "creator", "payout": None, "class": c["class"]} for c in every
                if c["class"] not in (*CLEAN, IDLE)]
    deducted, open_blocks = Counter(), {r["slug"] for r in v2_rows if r["withheld"]}
    for p, amounts in deductions.items():
        if p in payouts:
            deducted[slug_of(payouts[p]["creator_id"])] += sum(amounts)
    payable = [_compare_payable(c, v1_total[s], deducted[s], explained[s], incomplete.get(s, Counter()), s in open_blocks)
               for s, c in sorted(v2_by_slug.items()) if fees.get(s) != "exclude"]
    blocked += [{"creator": c["creator"], "period": "payable", "payout": None, "class": c["class"]} for c in payable
                if c["class"] not in CLEAN]
    ok = bool(compared) and not blocked and not incomplete  # incomplete data blocks for an excluded creator too
    od_l4 = _od_l4(out, ok, not incomplete)
    for b in out:
        del b["range"]
    return {"compare_version": COMPARE_VERSION, "mode": "shadow, read-only", "periods": out, "creators": every,
            "payable": payable, "not_checked_here": list(NOT_CHECKED_HERE),
            "one_system": [{"creator": c["creator"], "class": c["class"],
                            "missing_in": "V2" if c["creator"] in v1_status else "V1"}
                           for c in every if c["creator"] not in v1_status or c["creator"] not in v2_by_slug],
            "v2_ledger": {
                "complete": not incomplete,
                "incomplete_creators": sorted(incomplete),
                # genuine: nothing is missing, and what is posted nets to nothing
                "zero_creators": sorted(c["slug"] for c in v2_creators
                                        if not (c["creator_inr"] or c["other_inr"] or c["adjustments"])
                                        and c["slug"] not in incomplete),
                "postings": [{"creator": slug, "provider": provider, "state": state,
                              "complete": POSTING_STATES[state], "count": len(ids), "donations": sorted(ids)}
                             for (slug, provider, state), ids in sorted(states.items())]},
            "counts": {k: sum(b["class"] == k for b in out) for k in CLASSES},
            "blocked": blocked, "od_l4": od_l4, "ok": ok}


def run(conn: psycopg.Connection, v1: dict, inputs: dict, as_of: datetime.datetime, files: dict | None = None) -> dict:
    """Every V2 read in one REPEATABLE READ, read-only snapshot, then the comparison: a donation posted meanwhile is
    seen by all of the reads or by none. files: {input file: sha256}, for the record."""
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        rows = cur.execute(V2_ROWS).fetchall()
        creators = cur.execute(V2_CREATORS, {"as_of": as_of}).fetchall()
        not_posted = cur.execute(V2_NOT_POSTED).fetchall()
        ledger_rows = cur.execute(check.LEDGER_ROWS).fetchall()
    if not creators:
        raise InputError("V2 has no creator: nothing to compare")
    read_at, head = creators[0]["read_at"], creators[0]["head"]
    if as_of > read_at:
        raise InputError("--as-of is in the future")
    postings = posting_states(not_posted, ledger_rows, {c["id"]: c["slug"] for c in creators})
    return with_digest({**compare(v1, rows, creators, inputs, postings), "inputs": files or {},
                        "v2_read": {"as_of": _utc(as_of), "read_at": _utc(read_at), "migration_head": head}})


def _utc(t: datetime.datetime) -> str:
    return t.astimezone(datetime.timezone.utc).isoformat()


def _as_of(value: str) -> datetime.datetime:
    try:
        t = datetime.datetime.fromisoformat(value.strip())
    except ValueError:
        t = None
    if t is None or t.tzinfo is None:
        raise InputError(f"--as-of must be an ISO 8601 time with an offset, got {value!r}")
    return t


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.ledger.shadow", description=__doc__.splitlines()[0])
    ap.add_argument("--export", required=True, type=pathlib.Path, help="directory of the V1 CSV export")
    ap.add_argument("--owner-inputs", type=pathlib.Path, help="the owner's L-ACCT-1 and L-FEE-2 JSON file")
    ap.add_argument("--as-of", required=True, help="the time the V1 export was cut at (ISO 8601 with an offset)")
    args = ap.parse_args(argv)
    try:
        as_of = _as_of(args.as_of)
        inputs = load_owner_inputs(args.owner_inputs)
        v1 = read_export(args.export)
        files = {"owner_inputs": _sha256(args.owner_inputs),
                 **{f"{name}.csv": _sha256(args.export / f"{name}.csv") for name in V1_FILES}}
        from app.core.config import get_settings
        params = conninfo_to_dict(get_settings().db_conninfo())
        params.pop("password", None)  # peer authentication as the read-only role, as the ledger checker does
        params.update(user=ROLE, application_name="hyperchat-ledger-shadow",
                      options=f"-c statement_timeout={STATEMENT_TIMEOUT}")
        with psycopg.connect(make_conninfo(**params)) as conn:
            report = run(conn, v1, inputs, as_of, files)
    except InputError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    except psycopg.Error as e:  # no partial report; the type and code only (a message may hold connection details)
        print(f"failed: the V2 database could not be read ({type(e).__name__} {e.sqlstate or '-'}); nothing was compared",
              file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, indent=1))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
