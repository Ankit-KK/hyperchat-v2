"""SQL for payments (runs as hyperchat_app; DML only). Indexes used:

  creator payment settings   streamers primary key (+ streamer_payment_health primary key)     1 row
  donation by our order id   donations_order_id_key (unique)                                    1 row
  donation by Razorpay order order_lookup_razorpay_order_id_key (unique), else
                             donations_provider_order_idx (legacy rows outside order_lookup)    1 row

Completion (migration 0053, SEC-02): only public.razorpay_webhook_receive marks a donation paid, from the signed raw
webhook verified inside PostgreSQL. receive() calls it in ONE transaction with what the definer leaves to the API: the
realtime events and jobs of a completion and PAY-15's accounting settle (the definer writes the refund alert for a
capture it cannot credit itself). Either all of it commits or none of it does. The donations guard refuses a runtime role's
own write to 'success', so confirm and the status poll only read.
"""

import logging
from datetime import datetime

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.audio.repository import AI_RECENT_SQL
from app.jobs.queue import enqueue
from app.legal import viewer
from app.payments import accounting, rules
from app.realtime import outbox
from app.soundboard.repository import SoundboardRepository

log = logging.getLogger("hyperchat.payments")
# OD-7 (W4 B): a settle error of these classes is the connection's or the server's, not the evidence's: it fails the
# whole delivery (the provider retries it). Any other failure is the evaluation's and is rolled back to a savepoint.
_TRANSIENT_CLASSES = ("08", "40", "53", "57", "58")

# V2 provenance (the one rule): created by the checkout API, which always writes payment_account and
# provider_order_id, and not imported (the ETL writes legacy_source_table and never payment_account; runtime roles
# cannot set or clear legacy_source_table, migration 0030). A row matching neither this nor the imported form, or both,
# is ambiguous: never reconciled, never reversed automatically. Migration 0032's accounting function checks the same.
V2_PROVENANCE = "d.legacy_source_table IS NULL AND d.payment_account IS NOT NULL AND d.provider_order_id IS NOT NULL"
LEGACY_PROVENANCE = "d.legacy_source_table IS NOT NULL AND d.payment_account IS NULL"

_DONATION = """d.id::text AS id, d.order_id, d.provider_order_id, d.amount, d.currency::text AS currency,
    d.payment_status, d.status_token_hash, d.provider_payment_id, d.payment_provider,
    COALESCE(d.payment_account, s.razorpay_account) AS account, s.streamer_slug,
    d.legacy_source_table IS NOT NULL AS imported, d.created_at, d.moderation_status"""

HEALTH_MESSAGES = {  # streamer_payment_health.error_message: never a secret or a variable value
    "ok": None,
    "missing_key": "razorpay credentials are not configured",
    "invalid_key": "razorpay rejected the credentials",
    "network_error": "razorpay api unreachable",
}


class SoundRemoved(Exception):
    """The creator's own sound left their board before the donation could be written."""


class PaymentRepository:
    def __init__(self, connection_factory, vaani_creators: frozenset[str] = rules.VAANI_CREATORS,
                 accounting: bool = False) -> None:
        # accounting: PAY-15 evidence evaluation (HYPERCHAT_PAYMENT_ACCOUNTING_ENABLED); it still evaluates only while
        # the database state is 'active' (_settle_accounting, under the L-1 state lock)
        self._conn, self.vaani_creators, self.accounting = connection_factory, vaani_creators, accounting

    async def _one(self, sql: str, params: tuple | dict) -> dict | None:
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            return await cur.fetchone()

    # ── checkout ────────────────────────────────────────────────────────────
    async def recent_ai(self, streamer_id: str, donor_name: str, kind: str) -> tuple[int, bool]:
        """Migration 0047: (this donor's paid AI requests of `kind` to this creator in the last hour, whether one is
        still waiting for its audio job): the checkout pre-check, the same query the audio job runs."""
        row = await self._one(AI_RECENT_SQL, {"sid": streamer_id, "name": donor_name, "kind": kind, "did": None,
                                              "mins": rules.AI_WINDOW_MINUTES})
        return row["n"], row["in_flight"]

    async def viewer_terms(self) -> dict:
        """Migration 0092: the switch and the current Viewer Interaction Terms (app.legal.viewer)."""
        return await viewer.current(self._conn)

    async def payment_settings(self, streamer_id: str) -> dict:
        return await self._one("""
            SELECT s.order_prefix, s.razorpay_account, h.status AS health_status, h.on_hold AS health_on_hold,
                   h.last_checked_at AS health_checked_at
            FROM public.streamers s LEFT JOIN public.streamer_payment_health h ON h.streamer_id = s.id
            WHERE s.id = %s
        """, (streamer_id,))

    async def record_health(self, streamer_id: str, status: str) -> None:
        await self._one("""
            INSERT INTO public.streamer_payment_health (streamer_id, status, error_message, on_hold, last_checked_at)
            VALUES (%(sid)s, %(status)s, %(message)s, %(hold)s, now())
            ON CONFLICT (streamer_id) DO UPDATE SET status = EXCLUDED.status,
                error_message = EXCLUDED.error_message, on_hold = EXCLUDED.on_hold, last_checked_at = now()
            RETURNING streamer_id
        """, {"sid": streamer_id, "status": status, "message": HEALTH_MESSAGES[status], "hold": status != "ok"})

    async def create_donation(self, row: dict) -> str:
        """The pending donation and its order_lookup row, together or not at all. order_lookup maps the provider's order
        (a Razorpay order or, migration 0058, a Stripe Checkout Session) to the donation: insert-only for the API
        (0056), it is how both receive definers find the donation."""
        row = {"payment_provider": "razorpay", "intent_id": None, **row}
        routing = row.pop("routing", None)
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            if row.get("soundboard_key"):
                # The creator's soundboard lock (every hide, delete, replace and swap takes it): either this donation
                # commits first, and its audio is then kept, or the removal does and nothing is written.
                await SoundboardRepository._lock(cur, row["streamer_id"])
                await cur.execute("SELECT 1 FROM public.streamer_soundboard_slots s JOIN public.streamers c "
                                  "ON c.streamer_slug = s.streamer_slug WHERE c.id = %s AND s.is_visible "
                                  "AND s.audio_key = %s", (row["streamer_id"], row["soundboard_key"]))
                if await cur.fetchone() is None:
                    raise SoundRemoved()
            if routing is not None and row["intent_id"] is None:  # migration 0076: a new donation intent (OD-S01-3)
                terms = routing.get("viewer_terms")  # 0092: checked and stamped by the intents trigger
                await cur.execute("INSERT INTO public.donation_intents (streamer_id, status_token_hash, country, "
                                  "country_source, ip_hash, viewer_terms_version, viewer_terms_sha256) "
                                  "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id::text AS id",
                                  (row["streamer_id"], row["status_token_hash"], routing["country"],
                                   routing["country_source"], routing["ip_hash"], terms and terms.version,
                                   terms and terms.sha256))
                row["intent_id"] = (await cur.fetchone())["id"]
            await cur.execute("""
                INSERT INTO public.donations (streamer_id, order_id, payment_provider, provider_order_id,
                    payment_account, donor_name, amount, currency, amount_inr, message, payment_status,
                    moderation_status, voice_message_url, hypersound_url, media_url, media_type,
                    ai_kind, ai_prompt, ai_seconds, status_token_hash, exchange_rate_inr, exchange_rate_id, intent_id)
                VALUES (%(streamer_id)s, %(order_id)s, %(payment_provider)s, %(provider_order_id)s, %(payment_account)s,
                    %(donor_name)s, %(amount)s, %(currency)s, %(amount_inr)s, %(message)s, 'pending', 'pending',
                    %(voice_message_url)s, %(hypersound_url)s, %(media_url)s, %(media_type)s,
                    %(ai_kind)s, %(ai_prompt)s, %(ai_seconds)s, %(status_token_hash)s, %(exchange_rate_inr)s,
                    %(exchange_rate_id)s, %(intent_id)s)
                RETURNING id::text AS id
            """, row)
            donation_id = (await cur.fetchone())["id"]
            await cur.execute("INSERT INTO public.order_lookup (razorpay_order_id, order_id, donation_id) "
                              "VALUES (%s, %s, %s)", (row["provider_order_id"], row["order_id"], donation_id))
            return donation_id

    # ── lookups ─────────────────────────────────────────────────────────────
    async def by_order_id(self, order_id: str) -> dict | None:
        return await self._one(f"SELECT {_DONATION} FROM public.donations d "
                               "JOIN public.streamers s ON s.id = d.streamer_id WHERE d.order_id = %s", (order_id,))

    async def by_provider_order(self, razorpay_order_id: str) -> dict | None:
        row = await self._one(f"""
            SELECT {_DONATION} FROM public.order_lookup o JOIN public.donations d ON d.id = o.donation_id
            JOIN public.streamers s ON s.id = d.streamer_id WHERE o.razorpay_order_id = %s
        """, (razorpay_order_id,))
        if row is not None:
            return row
        async with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"SELECT {_DONATION} FROM public.donations d JOIN public.streamers s "
                              "ON s.id = d.streamer_id WHERE d.provider_order_id = %s LIMIT 2", (razorpay_order_id,))
            rows = await cur.fetchall()
        return rows[0] if len(rows) == 1 else None  # ambiguous legacy duplicates are never guessed

    # ── reconciliation (Step G1) ────────────────────────────────────────────
    async def reconcile_candidates(self, min_age_seconds: int, max_age_seconds: int,
                                   limit: int) -> tuple[list[dict], dict]:
        """V2 pending/failed donations created between max_age and min_age ago, oldest first, at most `limit`,
        and the counts of everything NOT examined, in one read-only snapshot. V2 means created by the checkout
        API: payment_account set (create_donation always writes it) AND no legacy_source_table (the ETL writes
        that and never payment_account). A row matching neither or both is ambiguous: never eligible, counted."""
        # Razorpay orders only: a Stripe donation (0058) has no Razorpay order to look up; it is counted apart
        v2, legacy = f"{V2_PROVENANCE} AND d.payment_provider = 'razorpay'", LEGACY_PROVENANCE
        stripe = f"{V2_PROVENANCE} AND d.payment_provider = 'stripe'"
        window = ("d.created_at <= now() - make_interval(secs => %(min)s) "
                  "AND d.created_at >= now() - make_interval(secs => %(max)s)")
        params = {"min": min_age_seconds, "max": max_age_seconds, "limit": limit}
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SET TRANSACTION READ ONLY")
            await cur.execute(f"""
                SELECT {_DONATION}, d.payment_account AS own_account FROM public.donations d
                JOIN public.streamers s ON s.id = d.streamer_id
                WHERE d.payment_status IN ('pending', 'failed') AND {v2} AND {window}
                ORDER BY d.created_at, d.id LIMIT %(limit)s
            """, params)
            rows = await cur.fetchall()
            await cur.execute(f"""
                SELECT count(*) FILTER (WHERE {v2} AND {window}) AS in_window,
                       count(*) FILTER (WHERE {v2} AND d.created_at > now() - make_interval(secs => %(min)s)) AS too_recent,
                       count(*) FILTER (WHERE {v2} AND d.created_at < now() - make_interval(secs => %(max)s)) AS too_old,
                       count(*) FILTER (WHERE {legacy}) AS legacy_excluded,
                       count(*) FILTER (WHERE {stripe}) AS stripe_excluded,
                       count(*) FILTER (WHERE NOT ({v2}) AND NOT ({legacy}) AND NOT ({stripe})) AS ambiguous_provenance
                FROM public.donations d WHERE d.payment_status IN ('pending', 'failed')
            """, params)
            counts = await cur.fetchone()
        counts["beyond_limit"] = max(counts.pop("in_window") - len(rows), 0)
        return rows, counts

    # ── webhook (migration 0053) ────────────────────────────────────────────
    async def signers(self, body: bytes, signature: str | None) -> list[str] | None:
        """The accounts whose database-held webhook secret signs these exact bytes (0052's signer); None: no secret is
        configured (the route answers 503, never 401)."""
        return (await self._one("SELECT public.razorpay_webhook_signer(%s, %s) AS s", (body, signature)))["s"]

    async def db_shadow(self, body: bytes, signature: str | None,
                        parse: bool = True) -> tuple[list[str] | None, dict | None]:
        """Migration 0052's database signer and (parse) integrity parser over one raw webhook body (the shadow
        comparison, app.payments.shadow): the signing accounts (None: no secret configured) and the parsed evidence."""
        row = await self._one("SELECT public.razorpay_webhook_signer(%(raw)s, %(sig)s) AS signers, CASE WHEN "
                              "%(parse)s THEN public.razorpay_integrity_parse(%(raw)s) END AS parsed",
                              {"raw": body, "sig": signature, "parse": parse})
        return row["signers"], row["parsed"]

    async def moderation_facts(self, donation_id: str) -> dict | None:
        """What the auto-approve and !vaani rules read (the receive definer applies the ban hold itself)."""
        return await self._one("""
            SELECT d.voice_message_url IS NOT NULL AS has_voice,
                   -- 0047: an AI sound is inside the HyperSound option (always auto-approved)
                   (d.hypersound_url IS NOT NULL OR d.ai_kind IS NOT NULL) AS has_hypersound,
                   d.media_url IS NOT NULL AS has_media, d.message, s.streamer_slug,
                   s.text_approval_required, s.voice_approval_required, s.media_approval_required
            FROM public.donations d JOIN public.streamers s ON s.id = d.streamer_id WHERE d.id = %s
        """, (donation_id,))

    async def receive(self, body: bytes, signature: str | None, event_id: str | None, received_at: datetime,
                      moderation: dict) -> dict:
        """One signed webhook through public.razorpay_webhook_receive and its follow-ups, in one transaction. A capture
        nothing can be credited for gets its refund alert from the definer itself (once per payment id)."""
        return await self._receive("SELECT public.razorpay_webhook_receive(%s, %s, %s, %s, %s) AS r",
                                   (body, signature, event_id, received_at, Jsonb(moderation)))

    async def stripe_signers(self, body: bytes, header: str | None) -> dict | None:
        """Migration 0058's signer over one raw Stripe webhook: {"signers": [...], "reason"}; None: no secret is
        configured (the route answers 503, never 401)."""
        return (await self._one("SELECT public.stripe_webhook_signer(%s, %s) AS s", (body, header)))["s"]

    async def stripe_receive(self, body: bytes, header: str | None, received_at: datetime, moderation: dict) -> dict:
        """One signed Stripe webhook through public.stripe_webhook_receive and the same follow-ups as Razorpay's."""
        return await self._receive("SELECT public.stripe_webhook_receive(%s, %s, %s, %s) AS r",
                                   (body, header, received_at, Jsonb(moderation)))

    async def _receive(self, sql: str, params: tuple) -> dict:
        async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            result = (await cur.fetchone())["r"]
            donation_id, streamer_id = result.get("donation_id"), result.get("streamer_id")
            if result["result"] == "completed":
                await self._completed(cur, donation_id, streamer_id, result)
            elif result.get("integrity") and donation_id is not None:
                await self._settle_safely(cur, donation_id)  # evidence: today's in-transaction settle
            return result

    async def _completed(self, cur, donation_id: str, streamer_id: str, result: dict) -> None:
        """The non-financial follow-ups of a completion (Phase 8-11), as the API wrote them before 0053."""
        # Phase 9: the dashboard event commits with the payment (or neither does).
        await outbox.emit(cur, streamer_id, "new-donation", subject_id=donation_id)
        if result.get("vaani"):  # Phase 10 (P10-D13): a purely visual celebration, credited, no audio
            await outbox.emit_totals_changed(cur, streamer_id)
            await outbox.emit(cur, streamer_id, "vaani-celebration", subject_id=donation_id)
        else:
            auto = bool(result.get("auto"))
            # Phase 11: moderator notification (pending: now; auto-approved: when its audio is due, as legacy)
            await enqueue(cur, "moderator_notify", donation_id, {"donation_id": donation_id},
                          delay_seconds=rules.AUDIO_DELAY_SECONDS if auto else 0)
            if auto:  # the donor total was credited by the donations credit writer (0031) in the definer's UPDATE
                await enqueue(cur, "donation_audio", donation_id, {"donation_id": donation_id})
                await outbox.emit_totals_changed(cur, streamer_id)
        await self._settle_safely(cur, donation_id)  # evidence may have arrived before the capture

    async def _settle_safely(self, cur, donation_id: str) -> str | None:
        """OD-7 (W4 B): settle inside a savepoint. An evaluation failure never loses the signed evidence or the
        completion recorded in the same transaction: it rolls back to the savepoint, writes the critical
        payment_reversal_failed fact (migration 0084; the donation stays blocked from payout as evaluation_pending)
        and the delivery commits. python -m app.cli payment-accounting-sweep evaluates it again. A transient error re-raises."""
        try:
            async with cur.connection.transaction():
                return await self._settle_accounting(cur, donation_id)
        except psycopg.OperationalError:
            raise
        except Exception as exc:  # noqa: BLE001 - every non-transient failure of the evaluation is contained here
            sqlstate = getattr(exc, "sqlstate", None)
            if isinstance(exc, psycopg.Error) and (sqlstate is None or sqlstate[:2] in _TRANSIENT_CLASSES
                                                   or sqlstate == "55P03"):
                raise
            await cur.execute("SELECT public.payment_accounting_settle_failed(%s, %s) AS alerted",
                              (donation_id, sqlstate))
            log.error("accounting settle failed", extra={"donation_id": donation_id, "sqlstate": sqlstate,
                                                         "error": type(exc).__name__})
            return "failed"

    async def sweep_accounting(self, limit: int = 100) -> dict:
        """OD-7 (W4 B): evaluate again every paid V2 donation whose current evidence has no evaluation (the
        evaluation_pending payout block), one transaction each, lock order L-1. Nothing while accounting is off.
        A donation whose evaluation answers None (imported or ambiguous provenance, PAY15-D8) is counted as skipped,
        not settled: it stays evaluation_pending."""
        summary = {"pending": 0, "settled": 0, "failed": 0, "inactive": 0, "skipped": 0}
        if not self.accounting:
            return summary
        async with self._conn() as conn, conn.cursor() as cur:
            await cur.execute("SELECT DISTINCT donation_id::text FROM public.payment_payout_block_rows() "
                              "WHERE reason = 'evaluation_pending' ORDER BY 1 LIMIT %s", (limit,))
            pending = [r[0] for r in await cur.fetchall()]
        summary["pending"] = len(pending)
        for donation_id in pending:
            async with self._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                await self._lock_accounting_state(cur)  # L-1: the first lock
                outcome = await self._settle_safely(cur, donation_id)
            summary["failed" if outcome == "failed" else "inactive" if outcome == "inactive"
                    else "skipped" if outcome is None else "settled"] += 1
        return summary

    @staticmethod
    async def _lock_accounting_state(cur) -> dict:
        """PAY-15 6a, lock order L-1: the accounting state row FOR SHARE, as the FIRST lock of every transaction that
        may change accounting (before the donation, the donor total, jobs and the realtime outbox)."""
        # an owner function: FOR SHARE needs UPDATE privilege on the table, which the API role must not have
        await cur.execute("SELECT state, dispute_mode FROM public.payment_accounting_lock_state()")
        return await cur.fetchone()

    async def _settle_accounting(self, cur, donation_id: str) -> str | None:
        """PAY-15 stage 3 (migration 0032), only when accounting is enabled: evaluate the donation's CURRENT evidence
        (payment_integrity_current) with the PR 1 evaluator under the donation row lock, then apply the result through
        public.donation_accounting_apply, which re-derives a clear amount from the stored evidence it names (the
        references are not trusted) and lets the one credit writer move the donor total. Read after the lock: an
        evaluation committed later always sees every earlier delivery's evidence. Returns the function's outcome."""
        if not self.accounting:
            return None
        switch = await self._lock_accounting_state(cur)  # already held (L-1): re-read, no wait
        if switch["state"] != "active":
            return "inactive"  # off / frozen: nothing is evaluated (the database refuses it too)
        # OD-2 (0085): the Stripe mode, read after the L-1 lock in this transaction (the guard changes no mode while
        # active, and the lock blocks any state change until commit); NULL before 0085
        await cur.execute("SELECT to_jsonb(s) ->> 'stripe_dispute_mode' AS stripe_mode "
                          "FROM public.payment_accounting_state s")
        stripe_mode = (await cur.fetchone())["stripe_mode"]
        await cur.execute(f"""
            SELECT d.id::text AS id, d.streamer_id::text AS streamer_id, d.amount, d.amount_inr,
                   d.currency::text AS currency, d.payment_status, d.provider_payment_id, d.legacy_source_table,
                   ({V2_PROVENANCE}) AS v2
            FROM public.donations d WHERE d.id = %s FOR UPDATE
        """, (donation_id,))
        donation = await cur.fetchone()
        if donation is None or not donation["v2"]:
            return None  # PAY15-D8: imported or ambiguous provenance: reported, never reversed automatically
        await cur.execute("""
            SELECT kind, provider_ref, provider_payment_id, donation_id::text AS donation_id, match_type, phase,
                   status, amount_paise, currency, amount_deducted_paise, conflicting
            FROM public.payment_integrity_current WHERE donation_id = %s
        """, (donation_id,))
        rows = await cur.fetchall()
        # refunds-only (PAY15 S6A-D3): in mode hold a lost dispute is held, never applied (the database enforces it too)
        result = accounting.evaluate_in_mode(
            donation, rows, accounting.gateway_mode(donation, switch["dispute_mode"], stripe_mode))
        # a clear result counts exactly the attributed processed refunds and lost disputes; the database checks it
        refs = [] if result.hold else sorted(
            r["provider_ref"] for r in rows
            if r["donation_id"] == donation["id"] and donation["provider_payment_id"] is not None
            and r["provider_payment_id"] == donation["provider_payment_id"]
            and (r["kind"], r["status"]) in (("refund", "processed"), ("dispute", "lost")))
        await cur.execute("SELECT public.donation_accounting_apply(%s, %s, %s, %s, %s) AS outcome",
                          (donation_id, result.reversed_paise, result.hold,
                           sorted(result.flags & {"F-BOTH", "F-OPEN"}), refs))
        outcome = (await cur.fetchone())["outcome"]
        if outcome in ("evaluation", "resolved"):  # the reversal changed: the writer may have moved the total
            await outbox.emit_totals_changed(cur, donation["streamer_id"])
        return outcome

    async def integrity_report(self, since) -> list[dict]:
        """Current state per dispute / refund (payment_integrity_current), oldest deadline first. Read-only."""
        async with self._conn() as conn:
            await conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("""
                    SELECT c.provider_ref, c.kind, c.account, c.match_type, c.donation_id::text AS donation_id,
                           d.order_id, s.streamer_slug, c.phase, c.status, c.amount_paise, c.currency,
                           c.amount_deducted_paise, c.reason_code, c.respond_by, c.events, c.all_consistent,
                           c.conflicting, c.received_at,
                           r.applied_reversed_paise, r.hold AS accounting_hold, r.flags AS accounting_flags,
                           d.legacy_source_table IS NOT NULL AS imported
                    FROM public.payment_integrity_current c
                    LEFT JOIN public.donations d ON d.id = c.donation_id
                    LEFT JOIN public.streamers s ON s.id = d.streamer_id
                    LEFT JOIN public.donation_reversals r ON r.donation_id = c.donation_id
                    WHERE %(since)s::timestamptz IS NULL OR c.received_at >= %(since)s::timestamptz
                    ORDER BY c.respond_by NULLS LAST, c.received_at, c.provider_ref
                """, {"since": since})
                return await cur.fetchall()

    async def accounting_report(self) -> dict:
        """PAY-15 stage 5 (D6): the accounting state an operator reviews, read-only and complete (not limited by
        --since): held donations, F-BOTH review items, imported donations with evidence (D8, report only). Ids, enums
        and amounts only, never donor names or evidence payloads."""
        async with self._conn() as conn:
            await conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("""
                    SELECT r.donation_id::text AS donation_id, d.order_id, s.streamer_slug, r.hold,
                           r.applied_reversed_paise, r.captured_paise, r.flags, r.evaluated_at
                    FROM public.donation_reversals r
                    JOIN public.donations d ON d.id = r.donation_id
                    JOIN public.streamers s ON s.id = d.streamer_id
                    WHERE r.hold IS NOT NULL OR 'F-BOTH' = ANY (r.flags)
                    ORDER BY r.evaluated_at, r.donation_id
                """)
                review = await cur.fetchall()
                await cur.execute("""
                    SELECT d.id::text AS donation_id, d.order_id, s.streamer_slug, count(*) AS evidence
                    FROM public.payment_integrity_current c
                    JOIN public.donations d ON d.id = c.donation_id
                    JOIN public.streamers s ON s.id = d.streamer_id
                    WHERE d.legacy_source_table IS NOT NULL
                    GROUP BY d.id, d.order_id, s.streamer_slug
                    ORDER BY d.order_id
                """)
                imported = await cur.fetchall()
        return {"held": [r for r in review if r["hold"] is not None],
                "review_both": [r for r in review if "F-BOTH" in (r["flags"] or [])],
                "imported_with_evidence": imported}

    # PAY-15 stage 5b (D9): per provider payment with evidence, the latest valid refund snapshot S (by the provider's
    # event time, then receipt / record time and id, as the current-state view ranks), and P / Q = the processed /
    # pending amounts of that payment's CURRENT refund references (one row per reference: the view). Diagnostic only.
    REFUND_SNAPSHOT_SQL = """
        WITH snapshots AS (
            SELECT e.provider_payment_id, e.payment_amount_refunded_paise AS refunded, e.provider_event_at,
                   row_number() OVER (PARTITION BY e.provider_payment_id
                                      ORDER BY e.provider_event_at DESC NULLS LAST, e.received_at DESC,
                                               e.recorded_at DESC, e.id DESC) AS n
            FROM public.payment_integrity_events e WHERE e.payment_amount_refunded_paise IS NOT NULL
        ), refunds AS (
            SELECT c.provider_payment_id,
                   COALESCE(sum(c.amount_paise) FILTER (WHERE c.status = 'processed'), 0)::bigint AS processed,
                   COALESCE(sum(c.amount_paise) FILTER (WHERE c.status = 'pending'), 0)::bigint AS pending
            FROM public.payment_integrity_current c WHERE c.kind = 'refund' GROUP BY c.provider_payment_id
        ), payments AS (
            SELECT DISTINCT provider_payment_id FROM public.payment_integrity_events
        )
        SELECT p.provider_payment_id, s.refunded AS snapshot_refunded_paise, s.provider_event_at AS snapshot_at,
               COALESCE(r.processed, 0) AS processed_refunds_paise, COALESCE(r.pending, 0) AS pending_refunds_paise,
               d.id::text AS donation_id, d.order_id, st.streamer_slug
        FROM payments p
        LEFT JOIN snapshots s ON s.provider_payment_id = p.provider_payment_id AND s.n = 1
        LEFT JOIN refunds r ON r.provider_payment_id = p.provider_payment_id
        LEFT JOIN public.donations d ON d.provider_payment_id = p.provider_payment_id
        LEFT JOIN public.streamers st ON st.id = d.streamer_id
        ORDER BY p.provider_payment_id
    """

    async def refund_snapshot_report(self) -> dict:
        """PAY-15 stage 5b (D9): every provider payment with evidence, classified (read-only, report only):
        consistent (S = P), pending_refunds (P < S <= P + Q), missing_refund_evidence (S > P + Q: Razorpay reports
        more refunded than our refund evidence, a likely missed webhook), snapshot_behind (S < P), no_snapshot.
        Ids, amounts and times only. Nothing here is read by any money path."""
        async with self._conn() as conn:
            await conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(self.REFUND_SNAPSHOT_SQL)
                rows = await cur.fetchall()
        out = {k: [] for k in ("missing_refund_evidence", "pending_refunds", "snapshot_behind", "consistent",
                               "no_snapshot")}
        for row in rows:
            s, p, q = row["snapshot_refunded_paise"], row["processed_refunds_paise"], row["pending_refunds_paise"]
            if s is None:
                out["no_snapshot"].append(row)
            elif s == p:
                out["consistent"].append(row)
            elif s > p + q:
                out["missing_refund_evidence"].append(row)
            elif s > p:
                out["pending_refunds"].append(row)
            else:
                out["snapshot_behind"].append(row)
        return out
