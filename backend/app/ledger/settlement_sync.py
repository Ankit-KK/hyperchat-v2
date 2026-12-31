"""Automated settlement synchronization (owner decision A5, migration 0099): `python -m app.ledger.settlement_sync`.

One pass per start (deploy/systemd/hyperchat-settlement-sync.timer starts it every 15 minutes). For each provider whose
read-only credential is set, the database decides whether a sync is DUE (ledger_settlement_sync_start): a pending admin
request (POST /api/v1/admin/ledger/settlements/sync, step-up), or no success within
HYPERCHAT_SETTLEMENT_SYNC_INTERVAL_HOURS (default 6). A due provider's settlements are read through
app.ledger.settlement_sync_clients (GET only) from its watermark less SYNC_OVERLAP_DAYS, and each one is applied as
its own batch (ledger_settlement_sync_apply: whole or not at all; nothing is written when the stored state already says
the same), so a failure part-way keeps what was applied and the next pass resumes. The watermark only moves on success,
and a settlement the database neither stored nor reported makes the run a failure.

It never initiates a payment, refund, settlement, payout or transfer, and never records a bank receipt: a Stripe payout
into the US partner's bank establishes no HyperChat India funds control (A4's manual record governs that).

Migration 0156: the owner's per-provider switch in the database is authoritative. A provider switched off answers
'disabled' at start (nothing is read from the provider) and, if switched off during a run, at its next settlement (the
run then ends as failed with 'switched_off'). Each pass also reports which credentials the unit has, so the admin
overview can say present, missing or unknown.

Runs only as hyperchat_settle (EXECUTE on its six definers, no table access). With no credential set it reports both
providers' credentials as missing and refuses (exit 2) without any provider call. Exit 0: every provider succeeded, was not due or is switched off;
1: a provider failed.
"""

import asyncio
import logging
import sys
from datetime import UTC, datetime

from psycopg.types.json import Jsonb

from app.ledger.settlement_import import SettlementFileError, parse_razorpay, parse_stripe
from app.ledger.settlement_sync_clients import ProviderSettlement, SyncError, configured_clients

log = logging.getLogger("hyperchat.settlement_sync")
ROLE = "hyperchat_settle"
PARSERS = {"razorpay": parse_razorpay, "stripe": parse_stripe}
ACCOUNTED = {"applied", "already_applied", "conflict", "refused"}  # stored, or reported as a discrepancy
# A settlement's mutable state (status, on hold) is read again for this long after its creation. A Stripe payout takes
# days to arrive, and one shown as paid can still turn failed within 5 business days.
SYNC_OVERLAP_DAYS = {"razorpay": 3, "stripe": 14}


class SettlementSync:
    def __init__(self, connection_factory, now=lambda: datetime.now(UTC)) -> None:
        self._connect, self._now = connection_factory, now

    async def _call(self, sql: str, args: tuple) -> dict:
        async with self._connect() as conn, conn.cursor() as cur:
            await cur.execute(sql, args)
            return (await cur.fetchone())[0]

    async def report_credentials(self, provider: str, present: bool) -> None:
        await self._call("SELECT public.ledger_settlement_sync_config_report(%s, %s)", (provider, present))

    async def _apply(self, run: str, s: ProviderSettlement) -> str:
        refusal, rows = s.refusal, None
        if refusal is None:
            try:  # #345's own file parser: an API batch and a file batch of the same settlement give identical lines
                rows = PARSERS[s.provider](s.report, "minor").rows
            except SettlementFileError as exc:  # a code, never a value
                refusal = exc.code
        if refusal is not None:
            out = await self._call("SELECT public.ledger_settlement_sync_report(%s, %s, %s)", (run, s.ref, refusal))
        else:
            out = await self._call("SELECT public.ledger_settlement_sync_apply(%s, %s, %s, %s, %s, %s, %s)",
                                   (run, s.ref, s.status, s.utr, s.currency, s.reported_net_minor, Jsonb(rows)))
        return out["result"]

    async def run_provider(self, provider: str, client, interval_hours: int, lookback_days: int) -> str:
        start = await self._call("SELECT public.ledger_settlement_sync_start(%s, %s, %s, %s)",
                                 (provider, interval_hours, lookback_days, SYNC_OVERLAP_DAYS[provider]))
        if start["result"] != "started":
            return start["result"]  # not_due, or disabled (0156: the owner's switch is off, nothing was contacted)
        run, until = start["run_id"], self._now()
        since = datetime.fromisoformat(start["fetch_from"])
        results: dict[str, int] = {}
        code = None
        try:
            async for settlement in client.settlements(since, until):
                result = await self._apply(run, settlement)
                results[result] = results.get(result, 0) + 1
                if result == "disabled":  # switched off during the run (0156): stop reading, end the run as failed
                    code = "switched_off"
                    break
                if result not in ACCOUNTED:  # the rest still apply; the run fails, alerts and is read again
                    code = result
        except SyncError as exc:
            code = exc.reason
        except Exception as exc:  # noqa: BLE001 - recorded as a failed run (the database alerts), then the next provider
            log.exception("settlement sync failed", extra={"provider": provider, "error": type(exc).__name__})
            code = "internal_error"
        done = await self._call("SELECT public.ledger_settlement_sync_finish(%s, %s, %s, %s, %s)",
                                (run, code is None, code, until if code is None else None, sum(results.values())))
        if done["result"] != "finished":  # e.g. a clock ahead of the database's: no success is recorded
            log.error("settlement sync not recorded", extra={"provider": provider, "outcome": done["result"]})
            code = code or "not_recorded"
        log.info("settlement sync", extra={"provider": provider, "outcome": code or "succeeded", "results": results,
                                           "pages": client.pages})
        return "failed" if code else "succeeded"


async def stale_watch(connection_factory, stop: asyncio.Event, every_seconds: float = 3600) -> None:
    """The worker's hourly watchdog (as 0065's rates): the database alerts settlement_sync_stale once a day for a
    provider switched on (0156) with no success within its window since its last success or switching-on, so a
    stopped sync unit is noticed too. A provider switched off is never stale."""
    while not stop.is_set():
        try:
            async with connection_factory() as conn, conn.cursor() as cur:
                await cur.execute("SELECT public.ledger_settlement_sync_check_stale()")
                if (await cur.fetchone())[0]:
                    log.warning("settlement sync stale (alerted by the database)")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - e.g. the database is down: check again next hour
            log.warning("settlement sync stale check failed", extra={"error": type(exc).__name__})
        try:
            await asyncio.wait_for(stop.wait(), timeout=every_seconds)
        except TimeoutError:
            pass


async def run_cli(settings, connection_factory=None) -> int:
    if settings.db_user != ROLE:  # fail closed: never the API's or worker's credential
        print(f"refused: HYPERCHAT_DB_USER must be {ROLE}", file=sys.stderr)
        return 2
    clients = configured_clients(settings)
    if connection_factory is None:
        from app.cli import connection_factory as factory
        connection_factory = factory(settings)
    sync = SettlementSync(connection_factory)
    # 0156: the database cannot see this environment, so the unit says which credentials it has, also when it has none
    # (a removed key then reads 'missing', never a stale 'present')
    for provider in ("razorpay", "stripe"):
        await sync.report_credentials(provider, provider in clients)
    if not clients:
        print("refused: no settlement sync credential is set (HYPERCHAT_SETTLEMENT_SYNC_*); no provider was contacted",
              file=sys.stderr)
        return 2
    outcomes = {}
    for provider, client in clients.items():
        outcomes[provider] = await sync.run_provider(provider, client, settings.settlement_sync_interval_hours,
                                                     settings.settlement_sync_lookback_days)
        print(f"settlement sync {provider}: {outcomes[provider]}"
              + (" (the switch is off: nothing was contacted)" if outcomes[provider] == "disabled" else ""))
    return 0 if all(o in ("succeeded", "not_due", "disabled") for o in outcomes.values()) else 1


def main() -> int:
    from app.core.config import get_settings
    from app.core.logging import configure_logging
    settings = get_settings()
    configure_logging(settings.log_level)
    return asyncio.run(run_cli(settings))


if __name__ == "__main__":
    raise SystemExit(main())
