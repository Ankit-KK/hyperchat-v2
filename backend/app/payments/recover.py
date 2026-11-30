"""Single-operator payment recovery (migration 0053, SEC-04; owner 2026-11-29): complete ONE V2 donation whose capture
never arrived as a signed webhook, after Razorpay itself confirms it. Run as root with the release venv:

    python -B -m app.payments.recover --env-file /etc/hyperchat/api.env --order <our order id> \\
        --operator <your label> --reason "<why: the webhook delivery log checked, resend tried, ...>"

1. Reads the donation as hyperchat_readonly (its Razorpay order, account, amount).
2. Makes the three lookups of design §8.1 with the order's OWN account key: GET /orders/{id}, GET /orders/{id}/payments
   (exactly one captured payment, else it stops here), GET /payments/{id}. The SHA-256 of each raw response is kept,
   never the bodies (they carry payer details).
3. Asks for the order id typed out. Above the provisional Rs 5,000 it also needs a reason of at least 100 characters
   and the amount typed exactly as stored ("<amount> <currency>"): the enhanced single-operator review. There is no
   second label: one person typing two names is not dual control (register SEC-04).
4. Calls public.payment_recover_captured as hyperchat_payrecovery (peer, root only). The database re-checks everything
   against the locked donation, enforces the 15-minute age, the no-signed-completion and no-evidence rules and the 10
   per hour rate, writes the immutable audit row (a refusal too) and, on success, the payment, its follow-ups and the
   payment_recovered operator alert.

Fail closed: a Razorpay error, a timeout, several captures or any disagreement stops before the database is called.
Prints JSON (ids, codes and hash prefixes only). Exit 0 recovered or already paid, 1 refused by the database, 2 stopped
here.
"""

import argparse
import asyncio
import json
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.core.config import Settings
from app.payments.accounts import PaymentAccounts
from app.payments.razorpay import ORDER_ID, PAYMENT_ID, RazorpayClient, RazorpayError

READONLY, RECOVERY = "hyperchat_readonly", "hyperchat_payrecovery"
ENHANCED_ABOVE_INR = Decimal("5000")  # migration 0053 ENHANCED_ABOVE_INR (provisional, OD-7)
ENHANCED_REASON_MIN = 100
DONATION_SQL = """
    SELECT d.order_id, d.provider_order_id, d.payment_account, d.amount, d.currency::text AS currency, d.amount_inr,
           d.payment_status, d.legacy_source_table IS NOT NULL AS imported
    FROM public.donations d WHERE d.order_id = %s
"""


@asynccontextmanager
async def _connect(settings: Settings, role: str):
    """The API's database (host, port, name) as `role`, by peer authentication: no password is ever sent."""
    params = conninfo_to_dict(settings.db_conninfo())
    params.pop("password", None)
    params.update(user=role, application_name="hyperchat-recover")
    async with await psycopg.AsyncConnection.connect(make_conninfo(**params), autocommit=True) as conn:
        yield conn


class Stop(Exception):
    """Stopped before the database was asked (nothing written)."""


def _int(value):
    return value if type(value) is int and value >= 0 else None


def _str(value):
    return value if isinstance(value, str) and len(value) <= 64 else None


def ack_text(donation: dict) -> str:
    """The amount as the database renders it (numeric::text || ' ' || currency): what the operator types."""
    return f"{donation['amount']} {donation['currency']}"


async def gather(client, account, provider_order_id: str) -> dict:
    """The §8.1 evidence the definer checks, or Stop: three GETs, the response hashes and the fields that must agree."""
    if not ORDER_ID.match(provider_order_id or ""):
        raise Stop("order_id_invalid")
    try:
        order, order_sha, rid_order = await client.evidence(account, f"/orders/{provider_order_id}")
        listed, payments_sha, rid_payments = await client.evidence(account, f"/orders/{provider_order_id}/payments")
        items = listed.get("items")
        if not isinstance(items, list):
            raise Stop("payments_unreadable")
        captured = [i for i in items if isinstance(i, dict) and i.get("status") == "captured"]
        if len(captured) != 1:
            raise Stop(f"captured_payments_{min(len(captured), 9)}")  # none or several: never guessed
        payment_id = captured[0].get("id")
        if not isinstance(payment_id, str) or not PAYMENT_ID.match(payment_id):
            raise Stop("payment_id_invalid")
        payment, payment_sha, rid_payment = await client.evidence(account, f"/payments/{payment_id}")
    except RazorpayError as exc:
        raise Stop(f"razorpay_{exc.reason}") from None
    return {
        "account": account.name,
        "order": {"id": _str(order.get("id")), "amount": _int(order.get("amount")),
                  "currency": _str(order.get("currency")), "status": _str(order.get("status"))},
        "payments": {"captured": len(captured)},
        "payment": {"id": _str(payment.get("id")), "order_id": _str(payment.get("order_id")),
                    "status": _str(payment.get("status")), "captured": payment.get("captured") is True,
                    "amount": _int(payment.get("amount")), "currency": _str(payment.get("currency"))},
        "sha256": {"order": order_sha, "payments": payments_sha, "payment": payment_sha},
        "request_ids": [r for r in (rid_order, rid_payments, rid_payment) if isinstance(r, str)][:3],
        "fetched_at": datetime.now(UTC).isoformat(),
    }


def agrees(donation: dict, evidence: dict) -> str | None:
    """The tool's own check before the database's (which repeats it under the row lock): a reason code, or None."""
    subunits = int(donation["amount"] * 100)
    o, p = evidence["order"], evidence["payment"]
    if donation["imported"] or donation["payment_account"] is None:
        return "not_a_v2_checkout"
    if donation["payment_status"] not in ("pending", "failed"):
        return f"payment_status_{donation['payment_status']}"
    if o["id"] != donation["provider_order_id"] or p["order_id"] != donation["provider_order_id"]:
        return "order_mismatch"
    if o["status"] not in ("paid", "attempted"):
        return "order_status"
    if p["status"] != "captured" or not p["captured"]:
        return "not_captured"
    if o["currency"] != donation["currency"] or p["currency"] != donation["currency"]:
        return "currency_mismatch"
    if o["amount"] != subunits or p["amount"] != subunits:
        return "amount_mismatch"
    return None


async def run(settings: Settings, args, *, client=None, connect=None, ask=input, out=print) -> int:
    """The command. connect(role) yields an autocommit connection (default: settings.db_conninfo(role=...))."""
    connect = connect or (lambda role: _connect(settings, role))
    reason = (args.reason or "").strip()
    if not 10 <= len(reason) <= 2000 or not args.operator.strip() or len(args.operator) > 128:
        out(json.dumps({"result": "stopped", "reason": "operator_and_reason_required"}))
        return 2
    async with connect(READONLY) as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(DONATION_SQL, (args.order,))
        donation = await cur.fetchone()
    if donation is None:
        out(json.dumps({"result": "stopped", "reason": "not_found"}))
        return 2
    account = PaymentAccounts.from_settings(settings).for_payments(donation["payment_account"] or "")
    try:
        if account is None:
            raise Stop("account_not_configured")
        evidence = await gather(client or RazorpayClient(), account, donation["provider_order_id"])
        problem = agrees(donation, evidence)
        if problem:
            raise Stop(problem)
        enhanced = donation["amount_inr"] > ENHANCED_ABOVE_INR
        out(json.dumps({"order_id": donation["order_id"], "provider_order_id": donation["provider_order_id"],
                        "payment_id": evidence["payment"]["id"], "amount": str(donation["amount"]),
                        "currency": donation["currency"], "enhanced_review": enhanced,
                        "sha256": {k: v[:16] for k, v in evidence["sha256"].items()}}))
        if ask("Type the order id to recover it: ").strip() != donation["order_id"]:
            raise Stop("not_confirmed")
        ack = None
        if enhanced:  # the single-operator enhanced review: a detailed reason and the amount typed out
            if len(reason) < ENHANCED_REASON_MIN:
                raise Stop("enhanced_reason_too_short")
            ack = ask(f"Above Rs {ENHANCED_ABOVE_INR}: type the amount exactly as '{ack_text(donation)}': ").strip()
            if ack != ack_text(donation):
                raise Stop("amount_not_acknowledged")
    except Stop as stop:
        out(json.dumps({"result": "stopped", "reason": str(stop)}))
        return 2
    async with connect(RECOVERY) as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT public.payment_recover_captured(%s, %s, %s, %s, %s) AS r",
                          (donation["order_id"], Jsonb(evidence), args.operator.strip(), reason, ack))
        result = (await cur.fetchone())["r"]
    out(json.dumps(result, sort_keys=True))
    return 0 if result["result"] in ("recovered", "already_paid") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.payments.recover", description=__doc__.split("\n\n")[0])
    parser.add_argument("--env-file", help="the API's environment file (root-readable)")
    parser.add_argument("--order", required=True, help="our order id (donations.order_id)")
    parser.add_argument("--operator", required=True, help="your operator label (recorded and alerted)")
    parser.add_argument("--reason", required=True, help="why (10-2000 characters; 100+ above Rs 5,000)")
    args = parser.parse_args(argv)
    settings = Settings(_env_file=args.env_file) if args.env_file else Settings()
    return asyncio.run(run(settings, args))


if __name__ == "__main__":
    sys.exit(main())
