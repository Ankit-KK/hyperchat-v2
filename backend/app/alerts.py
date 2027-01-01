"""Operator failure alerts (docs/alerting.md): rows in public.system_alerts (migration 0005, columns used as they are),
delivered to one Discord channel by their own process (python -m app.alert_delivery, database role
hyperchat_alertdelivery, migration 0054). The worker only records (the payment-hold scan below).

Migration 0054: no runtime role writes the table. Rows are written by system_alert_record (kind, source and code
checked, the capture kinds deduplicated, at most 60 per kind and hour), and only the delivery role can claim an alert
or mark it delivered, so a stolen API / worker credential can neither delete, rewrite, mark delivered nor replay one.
It can still record well-formed alerts within each kind's rate (see migration 0054).

  source       the subsystem that failed: 'worker' (a job exhausted its attempts) or 'payments' (an account on hold)
  severity     'error'
  message      a short reason code (app.jobs.retry.reason_code), never free text
  context      {"kind": <alert kind>, <entity ids>} plus the delivery record, every key under the delivery_ prefix no
               runtime role can write: delivery_attempts, delivery_attempted_at, delivery_error (a reason code), and
               delivery_state once delivery ended without a send (migration 0107)
  notified_at  set when the alert reached the operator channel (NULL = recorded, not delivered)

Never a donor name, a message, a token or a key: every context value is a database id or a reason code. Recording is
best effort for the callers: an alert that cannot be written is logged and never fails the job it reports on.

The loop, every HYPERCHAT_ALERT_POLL_SECONDS:
  1. payment holds: a creator whose streamer_payment_health row went on hold (invalid_key / missing_key; never the
     transient network_error) gets one payment_on_hold alert (the payments code itself is not changed during the
     PAY-15 soak, so the hold is read from the row the checkout path writes)
  2. delivery (only with HYPERCHAT_ALERT_DISCORD_CHANNEL_ID and HYPERCHAT_DISCORD_BOT_TOKEN set), migration 0107: one
     message at a time across all delivery processes, at most one a second. A failed send is the channel's fault, not
     the alert's: everything waits (interval * 2^n, at most 15 minutes), then one alert is tried again, critical first.
       a critical alert     always its own message; undelivered after 7 days of failing it needs_manual_resolution:
                            still open, still announced when delivery works again, ended only by the owner
                            (system_alert_acknowledge)
       any other alert      two or more of a kind that waited over 10 minutes share one summary; after 7 days: expired
       a refused message    (Discord's 400) is sent once more as a fixed short text naming the alert id
     Nothing undelivered disappears: it stays listed (GET /api/v1/admin/alerts?delivered=false).
Delivery is at-least-once: a message sent whose notified_at write was lost is sent again.
"""

import asyncio
import logging
from datetime import datetime

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.jobs.retry import Permanent, Retryable, reason_code

log = logging.getLogger("hyperchat.alerts")
KINDS = ("job_failed", "payment_on_hold", "invite_failed",  # invite_failed: app.onboarding.auto_invite
         "kyc_account_unavailable",  # app.kyc.service: a user's pinned Didit account cannot take a session (0040)
         # app.payments.service webhook: Razorpay captured (or authorized) money for an order V2 has no donation for
         # (an unknown order, or an imported legacy order, which is never applied): it must be refunded by hand
         "captured_without_donation",
         "captured_without_donation_resolved",  # an admin marked one resolved (append-only; only payment_capture_resolve, 0134)
         # app.admin.service: an admin removed or changed authority (D11 email recovery, role, deactivation, link).
         # The Discord copy is the off-host record docs/backup-recovery.md re-applies from after a restore.
         "authority_changed",
         # app.admin.service (owner 2026-11-29, "Yes, alert me"): a creator was created (admin create or application
         # approval); the alert carries its name, slug and order prefix so the owner registers it in the payout system
         "creator_created",
         # app.payments.shadow (migration 0052, off by default): the database signer or integrity parser disagreed
         # with the API's for one webhook (reason codes and the event id only)
         "payment_shadow_divergence",
         # migration 0054, written only by the database: an alert kind over its hourly rate (once per kind and hour);
         # app.paymonitor (SEC-06): money Razorpay captured that HyperChat has not finalized past the threshold, and a
         # monitor run that failed
         "alerts_rate_limited", "payment_capture_unfinalized", "payment_monitor_failed",
         # migration 0053 (P4), written inline by payment_recover_captured as the owner: a recovery and its refusal
         "payment_recovered", "payment_recovery_refused",
         # migration 0054: an operator re-armed a given-up alert (system_alert_rearm, owner only; who, which, why)
         "alert_rearmed",
         # migration 0107: the owner acknowledged an alert nobody was sent (system_alert_acknowledge; who, which, why)
         "alert_acknowledged",
         # migration 0065 (F-1), written only by its exchange-rate definers as the owner (never system_alert_record): a
         # recorded or refused move, stale rates, repeated fetch failures, an owner override
         "exchange_rates_recorded_move", "exchange_rates_refused", "exchange_rates_not_current",
         "exchange_rates_fetch_failing",
         "exchange_rates_owner_override",
         # migration 0075 (W5, OD-7), written only by ledger_payout_shadow_build as the owner (critical): a creator's
         # shadow payout evaluation was blocked (the reason code; the blocked row keeps the evidence), or, with the
         # reason pay15_hold, instructed without a held or disputed donation (OD-4 (a))
         "ledger_payout_blocked",
         # migration 0084 (W4 B), written only by the database as the owner (source payments_reversals; context kind
         # and key, ids, codes and amounts only): payment_reversal_monitor (app.paymonitor, every run, both providers)
         # and payment_accounting_settle_failed (the API, OD-7)
         "payment_dispute_opened", "payment_dispute_closed", "payment_dispute_funds_withdrawn",
         "payment_refund_succeeded", "payment_refund_failed", "payment_reversal_held", "payment_reversal_failed",
         "payment_accounting_backlog", "payment_evidence_unattributed", "payment_refund_evidence_overdue",
         "payment_payout_gate_closed",
         # migration 0085 (W4 C): the monitor's charge-snapshot reconciliation and the Stripe receive's early fraud
         # warning (ids only; no block, evidence or money from the warning)
         "payment_reconciliation_mismatch", "payment_early_fraud_warning",
         # migration 0088 (W8): the Stripe reconciler's unmatched finding and the monitor's unsignaled expiry
         "stripe_reconciliation_unmatched", "stripe_expiry_unsignaled",
         # migration 0098 (A1), written only by its settle definer as the owner (critical), also on every walker
         # pass: newer evidence that differs from the record, or two evidence lines that disagree (ids only;
         # nothing is overwritten)
         "fx_settlement_conflict",
         # migration 0099 (A5), written only by the settlement sync definers as the owner (source settlement_sync;
         # context provider and settlement reference only): a failed run, a stale provider, a settlement discrepancy
         "settlement_sync_failed", "settlement_sync_stale", "settlement_discrepancy",
         # migration 0113, written only by agency_commission_release as the owner, in the release's own transaction
         # (source admin; agency id, release id and count): one row per release, outside the hourly limit
         "agency_commission_released",
         # migration 0133, written only by agency_verification_record as the owner, in its transaction (source admin; ids
         # and field names): an agency that was verified before was verified again
         "agency_payee_changed",
         # migration 0151 (Q-13), written only by the report definers as the owner (source reports; the period
         # and ids only): a report that does not reconcile with the ledger, or whose opening differs from the
         # previous month's stored closing; nothing was stored
         "report_not_reconciled", "report_opening_mismatch",
         # migration 9159, written only by the database as the owner (source payments_reversals; ids only): two people said
         # what a "closed" dispute meant; nobody else can answer a report; a confirmation's two people are one person
         "second_person_confirmed", "second_person_missing", "second_person_same")
DB_ONLY_KINDS = ("alerts_rate_limited", "payment_capture_unfinalized", "payment_monitor_failed", "payment_recovered",
                 "payment_recovery_refused", "alert_rearmed", "alert_acknowledged", "exchange_rates_recorded_move",
                 "exchange_rates_refused", "exchange_rates_not_current", "exchange_rates_fetch_failing", "exchange_rates_owner_override",
                 "ledger_payout_blocked",
                 "payment_dispute_opened", "payment_dispute_closed", "payment_dispute_funds_withdrawn",
                 "payment_refund_succeeded", "payment_refund_failed", "payment_reversal_held", "payment_reversal_failed",
                 "payment_accounting_backlog", "payment_evidence_unattributed", "payment_refund_evidence_overdue",
                 "payment_payout_gate_closed", "payment_reconciliation_mismatch", "payment_early_fraud_warning",
                 "stripe_reconciliation_unmatched", "stripe_expiry_unsignaled", "fx_settlement_conflict",
                 "settlement_sync_failed", "settlement_sync_stale", "settlement_discrepancy",
                 "agency_commission_released", "agency_payee_changed",
                 "report_not_reconciled", "report_opening_mismatch",
                 "second_person_confirmed", "second_person_missing", "second_person_same")
CAPTURE_KIND, RESOLVED_KIND = "captured_without_donation", "captured_without_donation_resolved"
# record()'s kinds; the capture kinds have their own methods (one per payment id, a resolution only of an open one)
RECORDED_KINDS = tuple(k for k in KINDS if k not in DB_ONLY_KINDS and k not in (CAPTURE_KIND, RESOLVED_KIND))
# captured_without_donation is written by migration 0053's receive definer only (never through the runtime path)
_OPEN_CAPTURES = f"""
    SELECT a.id::text AS id, a.created_at, a.message AS code, a.context->>'payment_id' AS payment_id,
           a.context->>'order_id' AS order_id, a.context->>'account' AS account,
           (a.context->>'amount_paise')::bigint AS amount_paise, a.context->>'currency' AS currency,
           a.context->>'donation_id' AS imported_donation_id, a.notified_at,
           q.provider, q.refunded_paise::bigint AS refunded_paise  -- so the row shows all a resolution's approval binds (0134)
    FROM public.system_alerts a JOIN public.payment_refund_queue q ON q.alert_id = a.id  -- one row per capture alert
    WHERE a.context->>'kind' = '{CAPTURE_KIND}'
      AND NOT EXISTS (SELECT 1 FROM public.system_alerts r WHERE r.context->>'kind' = '{RESOLVED_KIND}'
                      AND r.context->>'payment_id' = a.context->>'payment_id')
      -- a confirmed refund cannot be resolved too (0134): the refund queue follows it until the signed refund arrives
      AND q.operator_confirmed_at IS NULL"""
MAX_ATTEMPTS = 5  # 0054's budget per alert: still passed to system_alert_claim, ignored from migration 0107 on
REFUSED = "discord_rejected"  # a 4xx that is about the message, not the token, permission or channel
SUMMARY_IDS = 20  # ids named in one summary message; the admin page lists every alert
HOLD_STATUSES = ("invalid_key", "missing_key")
_COLUMNS = ("id::text AS id, source, severity, message AS code, context->>'kind' AS kind, "
            "context - 'kind' AS context, created_at, notified_at")


class Alerts:
    def __init__(self, connection_factory) -> None:
        self._conn = connection_factory

    async def _write(self, kind: str, source: str, code: str, context: dict) -> str | None:
        """Migration 0054: no runtime role writes system_alerts; system_alert_record checks kind, source, code and
        context, dedupes the capture kinds and rate-limits each kind. None: not recorded (duplicate or over the rate)."""
        async with self._conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute("SELECT public.system_alert_record(%s, %s, %s, %s)::text",
                              (kind, source, code, Jsonb(context)))
            row = await cur.fetchone()
        return row[0] if not isinstance(row, dict) else next(iter(row.values()))

    async def record(self, *, kind: str, source: str, code: str, **ids: str) -> str | None:
        """One alert row; `ids` are entity ids (or short codes) and go into the context as they are, cut at 80 chars.
        None when the kind is over its hourly rate (one alerts_rate_limited row says so)."""
        assert kind in RECORDED_KINDS
        return await self._write(kind, source, reason_code(code), {k: str(v)[:80] for k, v in ids.items() if v})

    async def open_captures(self) -> list[dict]:
        """Captured-without-donation payments that no admin has marked resolved yet, oldest first."""
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(_OPEN_CAPTURES + " ORDER BY a.created_at, a.id")
            rows = await cur.fetchall()
        # JSON-ready (the payment-integrity-report CLI prints it with json.dumps)
        return [{**r, **{k: r[k].isoformat() for k in ("created_at", "notified_at") if r[k] is not None}}
                for r in rows]

    async def job_failed(self, job, reason: str) -> None:
        """Worker hook (app.jobs.runner on_failure): a job finished 'failed' (attempts exhausted or a permanent error)."""
        try:
            await self.record(kind="job_failed", source="worker", code=reason, job_id=job.id, job_kind=job.kind,
                              dedupe_key=job.dedupe_key)
        except Exception as exc:  # noqa: BLE001 - alerting never fails what it reports on
            log.warning("alert not recorded", extra={"kind": "job_failed", "error": type(exc).__name__})

    async def holds(self) -> list[dict]:
        """Creators on hold now, each with the code of its latest payment_on_hold alert (None: never alerted)."""
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("""
                SELECT h.streamer_id::text AS streamer_id, h.status,
                       (SELECT a.message FROM public.system_alerts a
                        WHERE a.context->>'kind' = 'payment_on_hold' AND a.context->>'streamer_id' = h.streamer_id::text
                        ORDER BY a.created_at DESC LIMIT 1) AS alerted
                FROM public.streamer_payment_health h
                WHERE h.on_hold AND h.status = ANY(%s)
            """, (list(HOLD_STATUSES),))
            return await cur.fetchall()

    async def list(self, *, kind: str | None, delivered: bool | None, limit: int, offset: int) -> list[dict]:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"""
                SELECT {_COLUMNS}, public.system_alert_delivery_status(notified_at, context) AS status,
                       public.alert_next_attempt_at() AS next_attempt_at
                FROM public.system_alerts
                WHERE (%(kind)s::text IS NULL OR context->>'kind' = %(kind)s)
                  AND (%(delivered)s::boolean IS NULL OR (notified_at IS NOT NULL) = %(delivered)s)
                ORDER BY created_at DESC, id DESC LIMIT %(limit)s OFFSET %(offset)s
            """, {"kind": kind, "delivered": delivered, "limit": limit, "offset": offset})
            return [{**{k: v for k, v in row.items() if k not in ("status", "next_attempt_at")}, "delivery": _delivery(row)}
                    for row in await cur.fetchall()]

    async def health(self) -> dict:
        """Counts and times of alert delivery (migration 0107's alert_delivery_health), never an alert's content."""
        async with self._conn() as conn, conn.cursor() as cur:
            await cur.execute("SELECT public.alert_delivery_health()")
            row = await cur.fetchone()
        return row[0] if not isinstance(row, dict) else next(iter(row.values()))

    async def deliver_one(self, send, retry_base_seconds: float) -> str | None:
        """Claim the next due alert, `await send(alert)` it and record the outcome in the same transaction. Returns
        'sent' / 'retry', or None when nothing is due (or the channel is in its wait). `send` may return a reason code
        that is kept on the alert ('shortened').
        Runs as hyperchat_alertdelivery: the claim and delivered definers are the only things that role can do, and no
        other role can mark an alert delivered (migrations 0054, 0107)."""
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT public.system_alert_claim(%s, %s) AS row", (MAX_ATTEMPTS, float(retry_base_seconds)))
            row = (await cur.fetchone())["row"]
            if row is None:
                return None
            alert = _claimed(row)
            return await self._finish(cur, send, alert, "SELECT public.system_alert_delivered(%s, %s, %s) AS outcome",
                                      alert["id"], {"alert_id": alert["id"], "kind": alert["kind"]})

    async def deliver_batch(self, send) -> str | None:
        """The same for one outage notice or one summary of waiting non-critical alerts; None: there is none to send
        (always while a critical alert waits, and while the channel is failing)."""
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT public.system_alert_claim_batch() AS row")
            batch = (await cur.fetchone())["row"]
            if batch is None:
                return None
            return await self._finish(
                cur, send, batch, "SELECT public.system_alert_batch_delivered(%s::uuid[], %s, %s) AS outcome",
                batch.get("ids", []), {"batch": batch["type"], "kind": batch.get("kind")})

    async def _finish(self, cur, send, item: dict, sql: str, target, log_ids: dict) -> str:
        wait = None
        try:
            result, reason = "sent", await send(item)
        except (Retryable, Permanent) as exc:
            result, reason = "permanent" if isinstance(exc, Permanent) else "retryable", exc.reason
            wait = getattr(exc, "retry_after", None)  # Discord's own wait (a 429)
        await cur.execute(sql, (target, result, reason))
        outcome = (await cur.fetchone())["outcome"]
        if wait:
            await cur.execute("SELECT public.system_alert_channel_wait(%s)", (wait,))
        if result == "sent":
            log.info("alert delivered", extra={**log_ids, "note": reason})
        else:
            log.warning("alert delivery failed", extra={**log_ids, "reason": reason, "outcome": outcome})
        return outcome


def _delivery(row: dict) -> dict:
    """Where an alert's delivery stands, for the admin screen: the database's one status (the rule the claim and the
    retries use, migration 0107) and what belongs to it. About the Discord message only, never the case it reports."""
    status, context = row["status"], row["context"] or {}
    return {"status": status, "attempts": int(context.get("delivery_attempts") or 0),
            "next_attempt_at": row["next_attempt_at"] if status == "scheduled_retry" else None,
            "last_error": context.get("delivery_error") if status != "delivered" else None,
            "ended_because": context.get("delivery_state") if status.startswith("manual") else None,
            "resolved_at": context.get("delivery_acknowledged_at"),
            "resolved_by": context.get("delivery_acknowledged_by"),
            "resolved_reason": context.get("delivery_acknowledged_reason")}


def _claimed(row: dict) -> dict:
    """system_alert_claim's row (to_jsonb of the alert) in the shape of _COLUMNS."""
    context = dict(row.get("context") or {})
    when = row.get("notified_at")
    return {"id": row["id"], "source": row["source"], "severity": row["severity"], "code": row["message"],
            "kind": context.pop("kind", None), "context": context, "created_at": datetime.fromisoformat(row["created_at"]),
            "notified_at": datetime.fromisoformat(when) if when else None}


def discord_message(alert: dict, app_env: str) -> dict:
    """One Discord message for one alert: kind, source, reason code and entity ids only; no mention is ever parsed."""
    ids = " ".join(f"{k}={v}" for k, v in sorted(alert["context"].items()) if not k.startswith("delivery_"))
    text = (f"HyperChat {app_env} alert: {alert['kind']} ({alert['source']}, {alert['severity']}) "
            f"code={alert['code']} {ids} at={alert['created_at'].isoformat(timespec='seconds')} id={alert['id']}")
    if alert["context"].get("delivery_state") == "needs_manual_resolution":
        text = "ACTION NEEDED, not delivered for 7 days, open until the owner resolves it. " + text
    return _message(text)


def short_message(alert: dict, app_env: str) -> dict:
    """What is sent when Discord refuses an alert's own text: nothing variable but its severity and id."""
    return _message(f"HyperChat {app_env} alert ({alert['severity']}) id={alert['id']}: see the admin alerts page")


def batch_message(batch: dict, app_env: str) -> dict:
    """The outage notice, or one summary of waiting non-critical alerts of one kind."""
    if batch["type"] == "outage":
        return _message(f"HyperChat {app_env} alerts: delivery works again. It failed from {_at(batch['since'])} to "
                        f"{_at(batch['until'])}. Still to send: {batch['waiting']}. Needing manual resolution: "
                        f"{batch['manual']}. Expired, not sent: {batch['expired']}.")
    ids = batch["ids"]
    more = f" and {len(ids) - SUMMARY_IDS} more" if len(ids) > SUMMARY_IDS else ""
    return _message(f"HyperChat {app_env} alerts: {len(ids)} x {batch['kind']}, oldest {_at(batch['oldest'])}, newest "
                    f"{_at(batch['newest'])}; each is on the admin alerts page. ids={' '.join(ids[:SUMMARY_IDS])}{more}")


def _at(value: str) -> str:
    return datetime.fromisoformat(value).isoformat(timespec="seconds")


def _message(text: str) -> dict:
    return {"content": text[:2000], "allowed_mentions": {"parse": []}}


class AlertNotifier:
    """The worker loop (see the module docstring). `discord` is None (or `channel_id` unset) = record only."""

    def __init__(self, alerts: Alerts, *, discord, channel_id: str | None, app_env: str,
                 interval: float = 30.0, batch: int = 20, scan: bool = True, pace: float = 1.0) -> None:
        self.alerts, self.discord, self.channel_id, self.app_env = alerts, discord, channel_id, app_env
        self.interval, self.batch, self.pace = interval, batch, pace  # pace: seconds between two messages
        self.scan = scan  # the worker scans holds (and delivers nothing); app.alert_delivery delivers only
        self.held: dict[str, str | None] | None = None  # creator on hold -> its alerted status (None: not scanned yet)
        self.stopping: asyncio.Event | None = None

    @property
    def enabled(self) -> bool:
        return self.discord is not None and bool(self.channel_id)

    async def scan_holds(self) -> int:
        """Alert each creator that went on hold, or whose hold reason changed, since the last scan. On the first scan
        after a start, a hold whose latest alert already carries the same code is not alerted again. A hold counts as
        alerted only once its row is written: one over the hourly rate, or after a failed write, is tried again."""
        rows = await self.alerts.holds()
        held = {r["streamer_id"]: r["alerted"] for r in rows} if self.held is None else self.held
        self.held = {r["streamer_id"]: held.get(r["streamer_id"]) for r in rows}  # a cleared hold is forgotten
        new = 0
        for row in rows:
            if self.held[row["streamer_id"]] == row["status"]:  # the same hold with the same reason: already alerted
                continue
            if await self.alerts.record(kind="payment_on_hold", source="payments", code=row["status"],
                                        streamer_id=row["streamer_id"]) is not None:
                self.held[row["streamer_id"]] = row["status"]
                new += 1
        return new

    async def _send(self, payload: dict) -> None:
        await self.discord.create_message(self.channel_id, payload)

    async def _send_alert(self, alert: dict) -> str | None:
        try:
            await self._send(discord_message(alert, self.app_env))
            return None
        except Permanent as exc:
            if exc.reason != REFUSED:
                raise
        await self._send(short_message(alert, self.app_env))  # refused too: the channel is at fault
        return "shortened"

    async def _send_batch(self, batch: dict) -> None:
        await self._send(batch_message(batch, self.app_env))

    async def run_once(self) -> dict:
        counts = {"recorded": await self.scan_holds() if self.scan else 0, "sent": 0, "retry": 0}
        if self.enabled:
            for n in range(self.batch):
                if n and self.pace and not (self.stopping and self.stopping.is_set()):
                    await asyncio.sleep(self.pace)
                if self.stopping is not None and self.stopping.is_set():  # shutting down: the rest waits
                    break
                outcome = (await self.alerts.deliver_batch(self._send_batch)
                           or await self.alerts.deliver_one(self._send_alert, self.interval))
                if outcome is None:
                    break
                counts[outcome] += 1
                if outcome == "retry":  # the channel is failing: nothing else is due before its wait is over
                    break
        return counts

    async def run(self, stop: asyncio.Event) -> None:
        self.stopping = stop
        log.info("alert notifier started", extra={"delivery_enabled": self.enabled, "interval_s": self.interval})
        while not stop.is_set():
            try:
                counts = await self.run_once()
                if any(counts.values()):
                    log.info("alert notifier cycle", extra=counts)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - e.g. the database is down: try again next cycle
                log.warning("alert notifier cycle failed", extra={"error": type(exc).__name__})
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.interval)
            except TimeoutError:
                pass
        log.info("alert notifier stopped")
