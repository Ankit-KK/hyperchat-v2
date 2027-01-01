"""SEC-06: the captured-but-unfinalized monitor. python -m app.paymonitor, one run per invocation
(deploy/systemd/hyperchat-paymonitor.timer, every 5 minutes; its own OS user and HYPERCHAT_DB_USER=hyperchat_paymonitor,
migration 0054).

Independent of the webhook and of the donor's browser: a webhook outage, a wrong secret or a down receiver cannot also
hide a payment. Each run:
  1. asks Razorpay (each configured account, its own key) for the payments created between LOOKBACK and THRESHOLD ago,
     page by page (a hard page cap fails the run), and keeps the captured ones;
  2. compares them with HyperChat's donations by order id: every captured payment that is not the success payment of
     its order's donation (no donation, a donation not 'success', or a second, different capture on a paid donation:
     F8) gets one payment_capture_unfinalized alert (payment_monitor_alert: the order id, the payment id and the
     account only; never again for that payment id, and none for the payment that paid a donation);
  3. looks up, one order at a time (at most MAX_ORDER_LOOKUPS), the local V2 orders still pending or failed past the
     THRESHOLD that step 1 did not see captured, and alerts the same way when Razorpay lists a captured payment;
  4. W4 B (migration 0084): runs payment_reversal_monitor, which writes the dispute / refund / hold / backlog /
     unattributed-evidence / refund-evidence / payout-gate alerts for both providers (once per fact) and records its
     own run. A failure of it is recorded by payment_reversal_monitor_failed (the payout gate closes, one critical
     alert per hour), never as a failed capture-monitor run: checkout readiness is unchanged;
  5. Q92-G4 (migration 0157): lists the refunds and disputes Razorpay created since the last complete listing (at most
     one day per run), and once a day again those of the last 50 and 180 days, and records them
     (payment_razorpay_reconciler_record): a state the current signed evidence is not in blocks that donation's payout
     at once and is alerted at the next run. The daily listing also carries each dispute that waits for two people and is
     too old to be listed, read by its id (9159). A failure of it closes the Razorpay payout gate once the listing is 30
     minutes (the daily one 48 hours) behind; like 4 it never touches checkout readiness;
  6. records the run (payment_monitor_heartbeat). A failed run (a Razorpay error, the page cap, a database error) is
     recorded as failed and raises one payment_monitor_failed alert per hour and reason; payment_launch_readiness
     refuses checkout while the last run failed or is older than 15 minutes.
W8 (migration 0088): `--provider stripe` runs app.payments.stripe_monitor instead (its own unit, OS user and
read-only key; the same database role, OD-S08-1). Both record their runs per provider.
It never completes, credits or records evidence: its role can do none of that. Recovery is the operator's, through
the audited single-operator recovery (SEC-04). Logs and the summary carry counts, order and payment ids only.
"""

import argparse
import asyncio
import logging
import sys
import time
from datetime import UTC, datetime

from psycopg.types.json import Jsonb

from app.core.config import RAZORPAY_ACCOUNTS, Settings, get_settings
from app.core.logging import configure_logging
from app.payments.accounts import PaymentAccounts, key_mode
from app.payments.razorpay import RazorpayError, ReadOnlyRazorpayClient, parse_reversal
from app.payments.stripe import expected_mode
from app.payments.stripe_monitor import AGAIN_SECONDS, _epoch, coverage_span

log = logging.getLogger("hyperchat.paymonitor")
ROLE = "hyperchat_paymonitor"
THRESHOLD_SECONDS = 15 * 60  # SEC-05 provisional; calibrate against measured volume (OD-7)
LOOKBACK_SECONDS = 3 * 86400
MAX_PAGES = 20               # x 100 payments per account and run
MAX_ORDER_LOOKUPS = 50
# shortcut: 50 disputes that fail every day keep the others waiting (they stay blocked), rotate when the log line repeats
MAX_CASE_READS = 50
AGAIN_EVERY_SECONDS = 86400  # Q92-G4: how often the older refunds and disputes (AGAIN_SECONDS back) are listed again
LOCAL = ("SELECT provider_order_id, provider_payment_id FROM public.donations "
         "WHERE provider_order_id = ANY(%s) AND payment_status = 'success'")
PENDING = """SELECT provider_order_id, payment_account FROM public.donations
    WHERE payment_status IN ('pending', 'failed') AND legacy_source_table IS NULL AND payment_account IS NOT NULL
      AND provider_order_id IS NOT NULL
      AND payment_account = ANY(%(accounts)s)  -- Razorpay orders only (a Stripe donation's account is 'stripe', 0058)
      AND created_at <= now() - make_interval(secs => %(threshold)s)
      AND created_at >= now() - make_interval(secs => %(lookback)s)
    ORDER BY created_at, id LIMIT %(limit)s"""


class Monitor:
    def __init__(self, connection_factory, accounts: PaymentAccounts, client, *, clock=time.time,
                 refund_alert_inr_paise: int = 500_000, mode: str | None = None) -> None:
        self._conn, self.accounts, self.client, self.clock = connection_factory, accounts, client, clock
        self.refund_alert_inr_paise = refund_alert_inr_paise
        self.mode = mode  # the key mode this environment requires (None: any well-formed key, tests)

    async def _alert(self, cur, order_id: str, payment_id: str, account: str) -> bool:
        await cur.execute("SELECT public.payment_monitor_alert('razorpay', %s, %s, %s)",
                          (order_id, payment_id, account))
        return (await cur.fetchone())[0] is not None

    async def run_once(self) -> dict:
        summary = {"checked": 0, "alerted": 0, "looked_up": 0, "no_order": 0, "error": None}
        try:
            await self._run(summary)
        except RazorpayError as exc:  # fail closed: recorded, alerted, readiness refuses checkout
            summary["error"] = f"razorpay_{exc.reason}"
        except Exception as exc:  # noqa: BLE001 - e.g. the database: recorded below if it can be
            summary["error"] = "monitor_error"
            log.warning("payment monitor run failed", extra={"error": type(exc).__name__})
        summary["reconciler_error"] = await self._reconcile(summary)
        summary["reversal_error"] = await self._reversals(summary)
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT public.payment_monitor_heartbeat('razorpay', %s, %s, %s, %s, NULL, NULL)",
                              (summary["error"] is None, summary["checked"], summary["alerted"], summary["error"]))
        log.info("payment monitor run", extra=summary)
        return summary

    async def _reconcile(self, summary: dict) -> str | None:
        """Q92-G4: the refunds and disputes Razorpay lists, against the signed evidence. Returns the error."""
        accounts = [a for a in map(self.accounts.for_payments, RAZORPAY_ACCOUNTS) if a is not None]
        if not accounts:
            return None  # nothing to ask; the payout gate closes by itself once a paid donation exists
        try:
            now = int(self.clock())
            async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
                await cur.execute("SELECT anchor, watermark, again_at FROM public.payment_razorpay_coverage()")
                anchor, watermark, again_at = map(_epoch, await cur.fetchone())
            start, through = coverage_span(now, anchor, watermark)
            new = await self._listed(accounts, {"refunds": start, "disputes": start}, through)
            summary["findings_alerted"] = await self._record(
                new, datetime.fromtimestamp(start, UTC), datetime.fromtimestamp(through, UTC))
            summary["listed"] = len(new)
            if again_at is None or again_at <= now - AGAIN_EVERY_SECONDS:
                again = await self._listed(accounts, {k: now - s for k, s in AGAIN_SECONDS.items()},
                                           now - THRESHOLD_SECONDS)
                again += await self._cases(accounts, again)  # one record: a call of its own would pass for a full listing
                await self._record(again)
                summary["listed_again"] = len(again)
            return None
        except RazorpayError as exc:
            error = f"reconciler_{exc.reason}"
        except Exception as exc:  # noqa: BLE001 - recorded as the reconciler's own failed run
            error = "reconciler_error"
            log.warning("razorpay reconciler failed", extra={"error": type(exc).__name__})
        try:
            await self._record(None, error=error)
        except Exception as exc:  # noqa: BLE001 - the gate closes anyway once the watermark is 30 minutes old
            log.warning("razorpay reconciler failure not recorded", extra={"error": type(exc).__name__})
        return error

    async def _listed(self, accounts: list, since: dict, until: int) -> list[dict]:
        items = []
        for account in accounts:
            mode = key_mode(account.key_id)
            if mode == "unknown" or self.mode not in (None, mode):  # never evidence of another environment
                raise RazorpayError("key_mode")
            for kind, start in since.items():
                read = self.client.refunds if kind == "refunds" else self.client.disputes
                items += [{**item, "account": account.name, "mode": mode} for item in await read(account, start, until)]
        return items

    async def _cases(self, accounts: list, listed: list[dict]) -> list[dict]:
        """9159: the disputes waiting for two people that the listing does not reach, each read by its id. One that cannot
        be read is left out and counted: it alone stays blocked."""
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT provider_ref, account FROM public.provider_cases_unread(%s, %s)",
                              ([i["provider_ref"] for i in listed], MAX_CASE_READS + 1))
            unread = await cur.fetchall()
        items, failed, by_name = [], 0, {a.name: a for a in accounts}
        for ref, name in unread[:MAX_CASE_READS]:
            try:
                account = by_name.get(name)
                if account is None:
                    raise RazorpayError("account_not_configured")
                data, _ = await self.client.dated_dispute(account, ref)
                items.append({**parse_reversal("disputes", data), "account": name, "mode": key_mode(account.key_id)})
            except RazorpayError:
                failed += 1
        if failed or len(unread) > MAX_CASE_READS:
            log.warning("disputes waiting for people not all read", extra={
                "read": len(items), "failed": failed, "limit_reached": len(unread) > MAX_CASE_READS})
        return items

    async def _record(self, items: list | None, start=None, through=None, error: str | None = None) -> int:
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT public.payment_razorpay_reconciler_record(%s, %s, %s, %s)",
                              (None if items is None else Jsonb(items), start, through, error))
            return (await cur.fetchone())[0]

    async def _reversals(self, summary: dict) -> str | None:
        """W4 B: the reversal alerts, independent of Razorpay (they run even when step 1 failed). Returns the error."""
        try:
            async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
                await cur.execute("SELECT public.payment_reversal_monitor(%s)", (self.refund_alert_inr_paise,))
                summary["reversals"] = (await cur.fetchone())[0]
            return None
        except Exception as exc:  # noqa: BLE001 - recorded as the reversal monitor's own failed run
            log.warning("payment reversal monitor failed", extra={"error": type(exc).__name__})
        try:
            async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
                await cur.execute("SELECT public.payment_reversal_monitor_failed('reversal_monitor_error')")
        except Exception as exc:  # noqa: BLE001 - the gate closes anyway once its last run is 15 minutes old
            log.warning("payment reversal monitor failure not recorded", extra={"error": type(exc).__name__})
        return "reversal_monitor_error"

    async def _run(self, summary: dict) -> None:
        now = int(self.clock())
        captured = {}  # payment id -> (order id, account)
        for name in RAZORPAY_ACCOUNTS:
            account = self.accounts.for_payments(name)
            if account is None:
                continue
            for p in await self.client.captured_payments(account, now - LOOKBACK_SECONDS, now - THRESHOLD_SECONDS,
                                                         max_pages=MAX_PAGES):
                if p.order_id is None:
                    summary["no_order"] += 1  # not a HyperChat order (checkout always creates one)
                else:
                    captured[p.id] = (p.order_id, name)
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(LOCAL, (sorted({o for o, _ in captured.values()}),))
            # F8: only the payment that paid its order's donation is finalized; any other capture is alerted
            paid = {(order, payment) for order, payment in await cur.fetchall()}
            for payment_id, (order_id, name) in sorted(captured.items()):
                summary["checked"] += 1
                if (order_id, payment_id) not in paid and await self._alert(cur, order_id, payment_id, name):
                    summary["alerted"] += 1
            await cur.execute(PENDING, {"threshold": THRESHOLD_SECONDS, "lookback": LOOKBACK_SECONDS,
                                        "limit": MAX_ORDER_LOOKUPS, "accounts": list(RAZORPAY_ACCOUNTS)})
            pending = [(o, a) for o, a in await cur.fetchall() if o not in {x for x, _ in captured.values()}]
        for order_id, name in pending:  # orders the list did not show captured: asked one by one
            account = self.accounts.for_payments(name)
            if account is None:
                raise RazorpayError("account_not_configured")
            summary["looked_up"] += 1
            for p in await self.client.order_payments(account, order_id):
                if p.status == "captured" and p.order_id == order_id:
                    summary["checked"] += 1
                    async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
                        if await self._alert(cur, order_id, p.id, name):
                            summary["alerted"] += 1


async def run_stripe(settings: Settings, *, key: str | None = None, client=None) -> int:
    """W8: the Stripe monitor and reconciler with its own read-only restricted key (OD-S2; never an sk_ key)."""
    from app.cli import connection_factory
    from app.payments.stripe import ReadOnlyStripeClient, credential, restricted_key
    from app.payments.stripe_monitor import StripeMonitor
    if client is None:
        mode = expected_mode(settings.app_env)
        key = restricted_key(key if key is not None else credential("stripe-monitor-key"), mode)
        if key is None:  # before any request or heartbeat
            print(f"refused: the Stripe monitor needs its read-only {mode}-mode rk_ key (credential "
                  "stripe-monitor-key)", file=sys.stderr)
            return 2
        client = ReadOnlyStripeClient(key)
    summary = await StripeMonitor(connection_factory(settings), client,
                                  mode=expected_mode(settings.app_env)).run_once()
    print(f"stripe monitor: checked {summary['checked']}, alerted {summary['alerted']}, looked up "
          f"{summary['looked_up']}, expiry alerted {summary['expiry_alerted']}, findings alerted "
          f"{summary['findings_alerted']}, error {summary['error'] or 'none'}")
    return 0 if summary["error"] is None else 1


async def run(settings: Settings, provider: str = "razorpay") -> int:
    if settings.db_user != ROLE:  # fail closed: never with the API's credential
        print("refused: HYPERCHAT_DB_USER must be hyperchat_paymonitor", file=sys.stderr)
        return 2
    if provider == "stripe":
        return await run_stripe(settings)
    from app.cli import connection_factory  # the CLI's one-connection factory
    summary = await Monitor(connection_factory(settings), PaymentAccounts.from_settings(settings),
                            ReadOnlyRazorpayClient(),
                            refund_alert_inr_paise=settings.payment_refund_alert_inr_paise,
                            mode=expected_mode(settings.app_env)).run_once()
    print(f"payment monitor: checked {summary['checked']}, alerted {summary['alerted']}, looked up "
          f"{summary['looked_up']}, no order {summary['no_order']}, error {summary['error'] or 'none'}, reversals "
          f"{summary['reversal_error'] or 'ok'}, refunds and disputes {summary['reconciler_error'] or 'ok'}")
    return 0 if not (summary["error"] or summary["reversal_error"] or summary["reconciler_error"]) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.paymonitor")
    parser.add_argument("--provider", choices=("razorpay", "stripe"), default="razorpay")
    args = parser.parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level)
    return asyncio.run(run(settings, args.provider))


if __name__ == "__main__":
    raise SystemExit(main())
