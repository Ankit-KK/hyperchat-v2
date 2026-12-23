"""W8 (migration 0088): the Stripe payment monitor and reconciler. python -m app.paymonitor --provider stripe, one run per
invocation (deploy/systemd/hyperchat-paymonitor-stripe.timer, not installed: a separate owner go), as the database role
hyperchat_paymonitor (OD-S08-1) with its own OS user and its own read-only restricted key (OD-S2), delivered as the
systemd credential `stripe-monitor-key`; a full sk_ key, or a key of the wrong mode for app_env, is refused.

Each run:
  1. lists the Checkout Sessions created between LOOKBACK and THRESHOLD ago (a page cap fails the run) and alerts every
     paid one that is not the success payment of its Stripe donation (payment_monitor_alert('stripe', ...): no
     donation, a donation not 'success', or another PaymentIntent: F8);
  2. asks Stripe, one session at a time (at most MAX_SESSION_LOOKUPS), about the local Stripe attempts still pending or
     failed past THRESHOLD that step 1 did not list paid, and alerts the same way;
  3. alerts the attempts still pending 25 hours after creation with no signed outcome (payment_monitor_expiry_alerts);
  4. reconciles (OD-9 (b)): lists the refunds and disputes created in its coverage span and records every one no signed
     evidence of the same id covers (payment_reconciler_record: a finding blocks its donation's payout at once and is
     alerted when it is still unmatched at the next run). The span starts at the database's contiguous watermark (or
     the first paid V2 Stripe donation) minus OVERLAP and covers at most SPAN, up to THRESHOLD ago (D2). Q92-G6
     (0128): it also lists again the refunds created in the AGAIN window before the span, and the disputes in theirs,
     so a later change of an older object (a refund that fails after it succeeded, a dispute that is lost) whose
     event was lost is compared with the evidence too. The again listing is not coverage; a failure of it fails the
     run all the same;
  5. records the run with its coverage (payment_monitor_heartbeat('stripe', ...)). A failed or incomplete listing is a
     failed run: it covers nothing, so the payout gate stays closed over the hole until a later run lists it.
It never completes, credits, records evidence or calls a write endpoint. Logs carry counts and ids only.
"""

import logging
import time
from datetime import UTC, datetime

from psycopg.types.json import Jsonb

from app.payments import stripe_integrity
from app.payments.stripe import DISPUTE_ID, PAYMENT_INTENT, REFUND_ID, SESSION_ID, StripeError

log = logging.getLogger("hyperchat.paymonitor")
THRESHOLD_SECONDS = 15 * 60
LOOKBACK_SECONDS = 3 * 86400  # the capture listing (a session can be paid up to its 24 h expiry after creation)
OVERLAP_SECONDS = 3600  # the reconciler re-lists the last hour before its watermark
SPAN_SECONDS = 86400  # at most one day of refunds and disputes per run: a long backlog is caught up run by run
# Q92-G6: how far back an object is listed again. shortcut: every run, bounded by the page cap (a cap failure fails the
# run); calibrate against measured volume before Stripe goes live (Q-106 read volume)
AGAIN_SECONDS = {"refunds": 50 * 86400, "disputes": 180 * 86400}
MAX_SESSION_LOOKUPS = 50
LOCAL = ("SELECT provider_order_id, provider_payment_id FROM public.donations WHERE payment_account = 'stripe' "
         "AND provider_order_id = ANY(%s) AND payment_status = 'success'")
PENDING = """SELECT provider_order_id FROM public.donations
    WHERE payment_account = 'stripe' AND payment_status IN ('pending', 'failed') AND legacy_source_table IS NULL
      AND provider_order_id IS NOT NULL  -- the monitor role reads non-PII columns only (0054); Stripe: account 'stripe'
      AND created_at <= now() - make_interval(secs => %(threshold)s)
      AND created_at >= now() - make_interval(secs => %(lookback)s)
      AND NOT provider_order_id = ANY(%(listed)s)
    ORDER BY created_at, id LIMIT %(limit)s"""


def _epoch(t) -> int | None:
    return int(t.timestamp()) if t is not None else None


def _pi(value):
    if isinstance(value, dict):  # expanded
        value = value.get("id")
    return value if isinstance(value, str) and PAYMENT_INTENT.match(value) else None


def reconciler_items(refunds: list, disputes: list, mode: str | None = None) -> tuple[list[dict], int]:
    """The listed refunds and disputes as payment_reconciler_record items, and how many name no PaymentIntent (they
    cannot belong to a Checkout donation). Fail closed: any other malformed object, or one whose livemode is not the
    key's mode, is StripeError("bad_response")."""
    items, skipped = [], 0
    for kind, objects, pattern in (("refund", refunds, REFUND_ID), ("dispute", disputes, DISPUTE_ID)):
        for o in objects:
            if not isinstance(o, dict) or (mode is not None and o.get("livemode") not in (None, mode == "live")):
                raise StripeError("bad_response", 200)
            pi = _pi(o.get("payment_intent"))
            if o.get("payment_intent") is None:
                skipped += 1
                continue
            ref, status, amount, currency = o.get("id"), o.get("status"), o.get("amount"), o.get("currency")
            if (pi is None or not isinstance(ref, str) or not pattern.match(ref) or not isinstance(status, str)
                    or type(amount) is not int or amount < 0 or not isinstance(currency, str)):
                raise StripeError("bad_response", 200)
            items.append({"kind": kind, "provider_ref": ref, "payment_id": pi, "status": status, "amount": amount,
                          "currency": currency, **({"mode": mode} if mode else {}),
                          **({"deducted": stripe_integrity.deducted(o)} if kind == "dispute" else {})})
    return items, skipped


def coverage_span(now: int, anchor: int | None, watermark: int | None) -> tuple[int, int]:
    """(from, through) of this run's refund and dispute listing: from the contiguous watermark (or the first paid V2
    Stripe donation; with neither, the capture LOOKBACK) minus OVERLAP, at most SPAN, never past THRESHOLD ago."""
    limit = now - THRESHOLD_SECONDS
    start = (watermark if watermark is not None else anchor if anchor is not None else now - LOOKBACK_SECONDS)
    start -= OVERLAP_SECONDS
    start = min(start, limit - OVERLAP_SECONDS)
    return start, min(start + SPAN_SECONDS, limit)


class StripeMonitor:
    def __init__(self, connection_factory, client, *, clock=time.time, mode: str | None = None) -> None:
        self._conn, self.client, self.clock, self.mode = connection_factory, client, clock, mode

    async def _alert(self, cur, session: str, intent: str) -> bool:
        await cur.execute("SELECT public.payment_monitor_alert('stripe', %s, %s, 'stripe')", (session, intent))
        return (await cur.fetchone())[0] is not None

    async def run_once(self) -> dict:
        summary = {"provider": "stripe", "checked": 0, "alerted": 0, "looked_up": 0, "expiry_alerted": 0,
                   "findings_alerted": 0, "skipped": 0, "covered_from": None, "covered_through": None, "error": None}
        try:
            await self._run(summary)
        except StripeError as exc:  # fail closed: recorded, alerted, the Stripe gate and readiness close
            summary["error"] = f"stripe_{exc.reason}"
        except Exception as exc:  # noqa: BLE001 - e.g. the database: recorded below if it can be
            summary["error"] = "monitor_error"
            log.warning("stripe monitor run failed", extra={"error": type(exc).__name__})
        ok = summary["error"] is None
        span = (summary["covered_from"], summary["covered_through"]) if ok else (None, None)
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT public.payment_monitor_heartbeat('stripe', %s, %s, %s, %s, %s, %s)",
                              (ok, summary["checked"], summary["alerted"], summary["error"], *span))
        log.info("stripe monitor run", extra={k: (v.isoformat() if isinstance(v, datetime) else v)
                                              for k, v in summary.items()})
        return summary

    async def _run(self, summary: dict) -> None:
        now = int(self.clock())
        sessions = await self.client.list_created("checkout_sessions", now - LOOKBACK_SECONDS, now - THRESHOLD_SECONDS)
        paid = {}
        for s in sessions:
            sid = s.get("id") if isinstance(s, dict) else None
            if not isinstance(sid, str) or not SESSION_ID.match(sid):
                raise StripeError("bad_response", 200)
            pi = _pi(s.get("payment_intent"))
            if s.get("status") == "complete" and s.get("payment_status") == "paid" and pi is not None:
                paid[sid] = pi
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(LOCAL, (sorted(paid),))
            done = {(o, p) for o, p in await cur.fetchall()}
            for sid, pi in sorted(paid.items()):  # F8: only the PaymentIntent that paid its donation is finalized
                summary["checked"] += 1
                if (sid, pi) not in done and await self._alert(cur, sid, pi):
                    summary["alerted"] += 1
            await cur.execute(PENDING, {"threshold": THRESHOLD_SECONDS, "lookback": LOOKBACK_SECONDS,
                                        "listed": [s.get("id") for s in sessions], "limit": MAX_SESSION_LOOKUPS})
            pending = [r[0] for r in await cur.fetchall()]
        for sid in pending:  # attempts the listing did not show paid: asked one by one
            summary["looked_up"] += 1
            state = await self.client.session_state(sid)
            if state.status == "complete" and state.payment_status == "paid" and state.payment_intent:
                summary["checked"] += 1
                async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
                    if await self._alert(cur, sid, state.payment_intent):
                        summary["alerted"] += 1
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT public.payment_monitor_expiry_alerts()")
            summary["expiry_alerted"] = (await cur.fetchone())[0]
            await cur.execute("SELECT anchor, watermark FROM public.payment_stripe_coverage()")
            anchor, watermark = await cur.fetchone()
        start, through = coverage_span(now, _epoch(anchor), _epoch(watermark))
        listed = {}
        for kind in ("refunds", "disputes"):
            listed[kind] = await self.client.list_created(kind, start, through)
            if start - 1 >= now - AGAIN_SECONDS[kind]:  # never the same object twice in one call
                listed[kind] += await self.client.list_created(kind, now - AGAIN_SECONDS[kind], start - 1)
        items, summary["skipped"] = reconciler_items(listed["refunds"], listed["disputes"], self.mode)
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT public.payment_reconciler_record(%s)", (Jsonb(items),))
            summary["findings_alerted"] = (await cur.fetchone())[0]
        summary["covered_from"] = datetime.fromtimestamp(start, UTC)
        summary["covered_through"] = datetime.fromtimestamp(through, UTC)
