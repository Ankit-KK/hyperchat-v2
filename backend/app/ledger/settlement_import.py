"""Settlement report parsing (ledger item 5, migration 0094): PURE, no database and no network.

An administrator uploads the gateway's own report; this module turns it into the whitelisted, normalised rows the
database definer `ledger_settlement_import` validates again. A file is accepted whole or not at all: any bad row,
unknown type or category, or missing column refuses it. Error messages carry a row number and a column NAME, never a
cell value (the reports can hold donor-identifying fields); columns not named below are dropped unread.

THE COLUMN MAPPING IS PROVISIONAL (`MAPPING = "provisional"`, stored on every file row). It is built from Stripe's
documented payout-reconciliation (itemised) columns and from Razorpay's documented settlement-reconciliation API fields;
Razorpay's Dashboard CSV column list is NOT in its docs. It is frozen against real exported files before any non-draft
use (docs/ledger-settlements.md). The amount unit is never guessed: the caller states `minor` (integer subunits, as the
Razorpay API) or `major` (decimals, as the Stripe CSV), and it is recorded with the file.

Sign convention (every line, the file's own currency): a payment's gross is positive, a refund's negative; fee and tax
are as the gateway states them; net = gross - fee - tax. Razorpay's own sample shows `credit` is already NET of fee and
tax (credit 97100 = amount 100000 - fee 2900) and `debit` GROSS of them (debit 100296 = amount 100000 + fee 296 + tax 46),
so gross is the row's `amount`, the direction comes from credit/debit, and a row whose credit or debit does not equal
that arithmetic refuses the file (a wrong mapping must not pass quietly). That is enforced for payments and refunds, the
compared kinds; a transfer or adjustment row (never compared; the sample's own figures do not add up) takes the signed
credit or debit as its net and derives its gross from it.

Each row also carries the line's MUTABLE state facts (settled, on_hold, provider_status, available_on, settled_at): a line
is compared with the ledger only when the provider says it is settled or available; unknown is pending.
"""

import csv
import hashlib
import io
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from app.payments.stripe import TWO_DECIMAL

MAPPING = "provisional"
MAX_BYTES = 10 * 1024 * 1024
MAX_ROWS = 50_000
MAX_CELL = 200
RAZORPAY_FORMAT, STRIPE_FORMAT = "razorpay-recon-1", "stripe-itemised-1"
_REF = re.compile(r"^[A-Za-z0-9_]{1,80}\Z")
_UTR = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
_CURRENCY = re.compile(r"^[A-Z]{3}\Z")
_MINOR = re.compile(r"^-?[0-9]{1,13}\Z")
_MAJOR = re.compile(r"^-?[0-9]{1,13}([.][0-9]{1,2})?\Z")
_RATE = re.compile(r"^[0-9]{1,10}([.][0-9]{1,8})?\Z")

_RAZORPAY_KINDS = {"payment": "payment", "refund": "refund", "adjustment": "adjustment", "transfer": "transfer"}
_STRIPE_KINDS = {"charge": "payment", "payment": "payment", "refund": "refund", "dispute": "dispute",
                 "dispute_reversal": "dispute", "fee": "fee", "payout": "payout", "payout_reversal": "payout",
                 "transfer": "transfer", "adjustment": "adjustment", "other_adjustment": "adjustment"}


class SettlementFileError(ValueError):
    """A refused file: `code` is the stable reason, `detail` a row number and/or column name, never a value."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


@dataclass(frozen=True)
class Parsed:
    format_version: str
    amount_unit: str
    rows: list


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _header(name: str) -> str:
    return re.sub(r"[\s\-]+", "_", (name or "").strip().lower())


def _read(data: bytes) -> tuple[list[str], list[tuple[int, dict]]]:
    if not data:
        raise SettlementFileError("empty")
    if len(data) > MAX_BYTES:
        raise SettlementFileError("too_large")
    if b"\x00" in data:
        raise SettlementFileError("bad_encoding")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SettlementFileError("bad_encoding") from None
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    try:
        raw_header = next(reader)
    except (StopIteration, csv.Error):
        raise SettlementFileError("empty") from None
    header = [_header(h) for h in raw_header]
    if len(set(header)) != len(header):
        raise SettlementFileError("duplicate_column")
    rows = []
    try:
        for number, cells in enumerate(reader, start=2):  # the header is line 1
            if not any(c.strip() for c in cells):
                continue  # a blank line
            if len(cells) != len(header) or any(len(c) > MAX_CELL * 5 for c in cells):
                raise SettlementFileError("bad_row", f"row {number}")
            if len(rows) >= MAX_ROWS:
                raise SettlementFileError("too_many_rows")
            rows.append((number, {h: c.strip() for h, c in zip(header, cells)}))
    except csv.Error:
        raise SettlementFileError("bad_row") from None
    if not rows:
        raise SettlementFileError("empty")
    return header, rows


def _need(header: list[str], required: tuple) -> None:
    missing = [c for c in required if c not in header]
    if missing:
        raise SettlementFileError("missing_column", ", ".join(missing))


def _given(row: dict, column: str) -> bool:
    """0130: whether the provider put a value in this cell (a missing column or a blank cell is not a value)."""
    return (row.get(column) or "").strip() != ""


def _amount(cell: str, unit: str, currency: str, number: int, column: str, *, blank_zero: bool = False) -> int:
    """One amount in minor units: `minor` is an integer, `major` a decimal of at most two places in a two-decimal
    currency (anything else is refused: a zero- or three-decimal currency is not guessed)."""
    cell = cell.strip()
    if cell == "" and blank_zero:
        return 0
    if unit == "minor":
        if not _MINOR.match(cell):
            raise SettlementFileError("bad_row", f"row {number}, column {column}")
        return int(cell)
    if currency not in TWO_DECIMAL or not _MAJOR.match(cell):
        raise SettlementFileError("bad_row", f"row {number}, column {column}")
    try:
        return int((Decimal(cell) * 100).to_integral_exact())
    except InvalidOperation:
        raise SettlementFileError("bad_row", f"row {number}, column {column}") from None


def _when(cell: str, number: int, column: str) -> str | None:
    """A UTC ISO timestamp from epoch seconds, `YYYY-MM-DD[ T]HH:MM:SS` (read as UTC) or ISO with an offset."""
    cell = cell.strip()
    if not cell:
        return None
    try:
        if re.fullmatch(r"[0-9]{9,11}", cell):
            moment = datetime.fromtimestamp(int(cell), UTC)
        else:
            moment = datetime.fromisoformat(cell.replace(" ", "T", 1).replace("Z", "+00:00"))
            moment = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
    except (ValueError, OverflowError, OSError):
        raise SettlementFileError("bad_row", f"row {number}, column {column}") from None
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _ref(cell: str, number: int, column: str, pattern=_REF) -> str:
    if not pattern.match(cell):
        raise SettlementFileError("bad_row", f"row {number}, column {column}")
    return cell


def _currency(cell: str, number: int, column: str = "currency") -> str:
    cell = cell.strip().upper()
    if not _CURRENCY.match(cell):
        raise SettlementFileError("bad_row", f"row {number}, column {column}")
    return cell


def _flag(cell: str, number: int, column: str) -> bool | None:
    cell = cell.strip().lower()
    if cell == "":
        return None
    if cell in ("true", "1", "yes", "y"):
        return True
    if cell in ("false", "0", "no", "n"):
        return False
    raise SettlementFileError("bad_row", f"row {number}, column {column}")


def parse_razorpay(data: bytes, unit: str) -> Parsed:
    """Razorpay settlement reconciliation lines (per entity: pay_, rfnd_, adj_, trf_). Gross is `amount`; a credit row's
    `credit` must be amount - fee - tax and a debit row's `debit` amount + fee + tax (the documented sample), else the
    file is refused. `settled` is the column if present, else inferred from a non-empty `settled_at` (provisional)."""
    header, rows = _read(data)
    _need(header, ("entity_id", "type", "settlement_id", "currency", "credit", "debit", "amount"))
    out = []
    for number, r in rows:
        kind = _RAZORPAY_KINDS.get(r.get("type", "").lower())
        if kind is None:
            raise SettlementFileError("unknown_type", f"row {number}")  # never guessed: a new type refuses the file
        currency = _currency(r["currency"], number)
        credit = _amount(r["credit"], unit, currency, number, "credit", blank_zero=True)
        debit = _amount(r["debit"], unit, currency, number, "debit", blank_zero=True)
        amount = _amount(r["amount"], unit, currency, number, "amount")
        fee = _amount(r.get("fee", ""), unit, currency, number, "fee", blank_zero=True)
        tax = _amount(r.get("tax", ""), unit, currency, number, "tax", blank_zero=True)
        # 0130: a blank cell is still 0 in the arithmetic above (unchanged), but it is recorded as not reported
        fee_reported, tax_reported = _given(r, "fee"), _given(r, "tax")
        if credit < 0 or debit < 0 or (credit > 0) == (debit > 0):  # exactly one side
            raise SettlementFileError("bad_row", f"row {number}, column credit")
        if kind in ("payment", "refund"):  # the compared kinds: the documented arithmetic is enforced
            if amount <= 0:
                raise SettlementFileError("bad_row", f"row {number}, column amount")
            if credit > 0:
                if credit != amount - fee - tax or kind == "refund":
                    raise SettlementFileError("bad_row", f"row {number}, column credit")
                gross, net = amount, credit
            else:
                if debit != amount + fee + tax or kind == "payment":
                    raise SettlementFileError("bad_row", f"row {number}, column debit")
                gross, net = -amount, -debit
        else:  # transfer, adjustment: never compared; the signed credit/debit is the net and the gross follows from it
            net = credit - debit
            gross = net + fee + tax
        entity = _ref(r["entity_id"], number, "entity_id")
        paid = r.get("payment_id", "")
        if kind == "payment":
            payment_id = entity  # the line IS the payment (pay_...)
        elif paid:
            payment_id = _ref(paid, number, "payment_id")
        elif kind == "refund":
            raise SettlementFileError("bad_row", f"row {number}, column payment_id")  # a refund must name its payment
        else:
            payment_id = None
        settled_at = _when(r.get("settled_at", ""), number, "settled_at")
        settled = _flag(r.get("settled", ""), number, "settled")
        if settled is None and settled_at is not None:
            settled = True
        out.append({
            "settlement_ref": _ref(r["settlement_id"], number, "settlement_id"),
            "utr": _ref(r["settlement_utr"], number, "settlement_utr", _UTR) if r.get("settlement_utr") else None,
            "line_ref": entity, "kind": kind, "provider_payment_id": payment_id, "currency": currency,
            "gross_minor": gross, "fee_minor": fee, "tax_minor": tax, "net_minor": net,
            "fee_reported": fee_reported, "tax_reported": tax_reported,
            "customer_facing_minor": None, "customer_facing_currency": None, "exchange_rate": None,
            "occurred_at": settled_at or _when(r.get("created_at", ""), number, "created_at"),
            "settled": settled, "on_hold": _flag(r.get("on_hold", ""), number, "on_hold"), "provider_status": None,
            "available_on": None, "settled_at": settled_at,
        })
    return Parsed(RAZORPAY_FORMAT, unit, out)


def parse_stripe(data: bytes, unit: str) -> Parsed:
    """The Stripe payout reconciliation (itemised) report: one balance transaction per row, in the payout's currency.
    The report's own `net` must equal gross - fee. A row without a payout id (a pending balance) refuses the file."""
    header, rows = _read(data)
    _need(header, ("automatic_payout_id", "balance_transaction_id", "reporting_category", "currency", "gross", "fee",
                   "net"))
    out = []
    for number, r in rows:
        kind = _STRIPE_KINDS.get(r.get("reporting_category", "").lower())
        if kind is None:
            raise SettlementFileError("unknown_type", f"row {number}")
        currency = _currency(r["currency"], number)
        gross = _amount(r["gross"], unit, currency, number, "gross")
        fee = _amount(r["fee"], unit, currency, number, "fee", blank_zero=True)
        if _amount(r["net"], unit, currency, number, "net") != gross - fee:
            raise SettlementFileError("bad_row", f"row {number}, column net")
        intent = r.get("payment_intent_id", "")
        facing, facing_currency = None, None
        if r.get("customer_facing_amount", ""):
            facing_currency = _currency(r.get("customer_facing_currency", ""), number, "customer_facing_currency")
            facing = _amount(r["customer_facing_amount"], unit, facing_currency, number, "customer_facing_amount")
        rate = r.get("exchange_rate", "")
        if rate and not _RATE.match(rate):
            raise SettlementFileError("bad_row", f"row {number}, column exchange_rate")
        out.append({
            "settlement_ref": _ref(r["automatic_payout_id"], number, "automatic_payout_id"), "utr": None,
            "line_ref": _ref(r["balance_transaction_id"], number, "balance_transaction_id"), "kind": kind,
            "provider_payment_id": _ref(intent, number, "payment_intent_id") if intent else None,
            "currency": currency, "gross_minor": gross, "fee_minor": fee, "tax_minor": 0, "net_minor": gross - fee,
            # 0130: the report has no tax column, so its tax is never reported (stored 0, read as not reported)
            "fee_reported": _given(r, "fee"), "tax_reported": False,
            "customer_facing_minor": facing, "customer_facing_currency": facing_currency,
            "exchange_rate": rate or None,
            "occurred_at": _when(r.get("created") or r.get("available_on", ""), number, "created"),
            # every row of a payout's report is in that payout, so it is available (provisional: a pending balance row
            # has no payout id and refuses the file)
            "settled": None, "on_hold": None, "provider_status": "available",
            "available_on": _when(r.get("available_on", ""), number, "available_on"), "settled_at": None,
        })
    return Parsed(STRIPE_FORMAT, unit, out)


def parse_report(provider: str, data: bytes, unit: str) -> Parsed:
    if unit not in ("minor", "major"):
        raise SettlementFileError("bad_request", "amount_unit")
    if provider == "razorpay":
        return parse_razorpay(data, unit)
    if provider == "stripe":
        return parse_stripe(data, unit)
    raise SettlementFileError("bad_request", "provider")
